"""
Grafo dinamico de reclutamiento (v2): roles y prompts por request.

Agentes:
  - Supervisor Recruiter (rutea)
  - Reclutador: screening de CVs vs puesto en dos pasos (map-reduce):
    analiza cada CV en una llamada individual y luego sintetiza el
    ranking/shortlist a partir de las fichas, sin reenviar los CVs crudos.
  - Entrevistador: genera preguntas personalizadas del shortlist aprobado
    usando las fichas de evaluacion (no los CVs completos).

Flujo:
    Supervisor -> Reclutador -> [PAUSA: humano aprueba shortlist]
        | no (tope MAX_AJUSTES)        | si
        v                              v
     vuelve al Reclutador      Entrevistador -> FINALIZAR
     (reutiliza las fichas ya calculadas)
"""
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Literal
from dotenv import load_dotenv
from langchain_openai import ChatOpenAI
from langchain_core.messages import AIMessage, SystemMessage, HumanMessage
from openai import APITimeoutError, RateLimitError
from pydantic import BaseModel
from langgraph.graph import StateGraph, MessagesState, START, END
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command, interrupt
import sqlite3
import threading

load_dotenv()

PROVIDER = os.getenv("PROVIDER", "openai").strip().lower()
MODEL_TIMEOUT_SECONDS = float(os.getenv("MODEL_TIMEOUT_SECONDS", "120"))
# Reintentos por llamada ante timeouts o limites de velocidad transitorios.
INTENTOS_LLM = max(1, int(os.getenv("INTENTOS_LLM", "3")))
REINTENTO_ESPERA_BASE = float(os.getenv("REINTENTO_ESPERA_BASE", "5"))
log = logging.getLogger("uvicorn.error")

def build_model():
    opciones = {"temperature": 0, "timeout": MODEL_TIMEOUT_SECONDS, "max_retries": 0}
    if PROVIDER == "groq":
        api_key = os.getenv("GROQ_API_KEY", "").strip()
        if not api_key:
            raise ValueError("GROQ_API_KEY es requerido cuando PROVIDER=groq.")
        return ChatOpenAI(
            model=os.getenv("MODEL", "llama-3.3-70b-versatile"),
            api_key=api_key,
            base_url="https://api.groq.com/openai/v1",
            **opciones,
        )
    if PROVIDER == "openai":
        return ChatOpenAI(model=os.getenv("MODEL", "gpt-5-mini"), **opciones)
    if PROVIDER == "vercel_ai_gateway":
        api_key = (
            os.getenv("VERCEL_AI_GATEWAY_API_KEY")
            or os.getenv("AI_GATEWAY_API_KEY")
            or ""
        ).strip()
        if not api_key:
            raise ValueError(
                "VERCEL_AI_GATEWAY_API_KEY o AI_GATEWAY_API_KEY es requerido "
                "cuando PROVIDER=vercel_ai_gateway."
            )
        return ChatOpenAI(
            model=os.getenv("MODEL", "reflection/beam-free"),
            api_key=api_key,
            base_url="https://ai-gateway.vercel.sh/v1",
            **opciones,
        )
    raise ValueError(
        f"PROVIDER no admitido: {PROVIDER}. Usá 'groq', 'openai' o "
        "'vercel_ai_gateway'."
    )

model = build_model()
MAX_AJUSTES = int(os.getenv("MAX_AJUSTES", "2"))
# Llamadas simultaneas al modelo durante el analisis individual de CVs.
CONCURRENCIA_ANALISIS = max(1, int(os.getenv("CONCURRENCIA_ANALISIS", "4")))
CHECKPOINT_DB = os.getenv("CHECKPOINT_DB", "checkpoints_reclutador.sqlite")
_postgres_checkpointer = None
_checkpointer_lock = threading.Lock()

def postgres_checkpointer():
    global _postgres_checkpointer
    with _checkpointer_lock:
        if _postgres_checkpointer is None:
            from langgraph.checkpoint.postgres import PostgresSaver
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
            pool = ConnectionPool(
                os.environ["DATABASE_URL"], min_size=1, max_size=8,
                kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
                open=True)
            pool.wait()
            checkpointer = PostgresSaver(pool)
            try:
                checkpointer.setup()
            except Exception:
                pool.close()
                raise
            _postgres_checkpointer = checkpointer
        return _postgres_checkpointer

class RouteDecision(BaseModel):
    next: Literal["reclutador", "entrevistador", "FINALIZAR"]

class EstadoProceso(MessagesState):
    puesto: str
    caracteristicas: str
    cvs: list[dict]
    evaluaciones: list[str]

def mensajes_para_modelo(messages):
    if PROVIDER == "groq":
        return [message.model_copy(update={"name": None}) for message in messages]
    return messages

def invocar_con_reintentos(llamada, descripcion: str):
    """Ejecuta una llamada al modelo con reintentos ante timeouts y rate limits."""
    ultimo_error = None
    for intento in range(INTENTOS_LLM):
        try:
            return llamada()
        except APITimeoutError as e:
            ultimo_error, motivo = e, "timeout"
        except RateLimitError as e:
            texto = str(e).lower()
            if "credits" in texto or "insufficient_quota" in texto:
                raise
            ultimo_error, motivo = e, "límite de solicitudes"
        if intento == INTENTOS_LLM - 1:
            raise ultimo_error
        espera = REINTENTO_ESPERA_BASE * (intento + 1)
        log.warning("%s: %s (intento %d/%d); reintento en %.0f s",
                    descripcion, motivo, intento + 1, INTENTOS_LLM, espera)
        time.sleep(espera)

def invocar_modelo(messages, descripcion: str = "llamada al modelo"):
    return invocar_con_reintentos(lambda: model.invoke(messages), descripcion)

def make_supervisor(members: list[str], system: str):
    router = model.with_structured_output(RouteDecision, method="function_calling")
    def supervisor(state: MessagesState) -> dict:
        decision = invocar_con_reintentos(lambda: router.invoke([
            SystemMessage(system + "\n\nMiembros del equipo: " + ", ".join(members)
                          + ". Elegi el proximo miembro o FINALIZAR."),
            *mensajes_para_modelo(state["messages"]),
        ]), "supervisor")
        return {"next": decision.next}
    return supervisor

def _contexto_puesto(state) -> str:
    return (f"POSICION: {state.get('puesto', '')}\n"
            f"CARACTERISTICAS DEL PUESTO: {state.get('caracteristicas', '')}")

def _fichas(state) -> str:
    return "\n\n".join(
        f"### {cv['nombre']}\n{evaluacion}"
        for cv, evaluacion in zip(state.get("cvs", []), state.get("evaluaciones", [])))

def make_reclutador(cfg: dict):
    """Screening en dos pasos: ficha por CV (map) y sintesis del ranking (reduce)."""
    sistema = f"Rol: {cfg['reclutador_rol']}\n\n{cfg['reclutador_prompt']}"

    def reclutador(state: EstadoProceso) -> dict:
        log.info("[equipo] trabaja: reclutador")
        evaluaciones = state.get("evaluaciones") or []
        cvs = state.get("cvs") or []

        if not evaluaciones:
            def analizar(cv: dict) -> str | Exception:
                consigna = (
                    "En este paso analizas UN SOLO CV de la lista recibida. Redacta una "
                    "ficha breve (maximo 250 palabras) que documente: (a) match de "
                    "habilidades tecnicas contra los requisitos must-have y nice-to-have, "
                    "(b) experiencia relevante, (c) seniority real vs. declarado, "
                    "(d) expectativa salarial y modalidad, solo si figuran, "
                    "(e) senales objetivas de riesgo. Si un dato no esta en el CV, "
                    "escribi 'no informado' y no lo asumas."
                )
                try:
                    respuesta = invocar_modelo([
                        SystemMessage(f"{sistema}\n\n{consigna}"),
                        HumanMessage(f"{_contexto_puesto(state)}\n\n"
                                     f"CV DE {cv['nombre']}:\n{cv['texto']}"),
                    ], f"analisis del CV de {cv['nombre']}")
                    return respuesta.content
                except Exception as e:
                    log.warning("No se pudo analizar el CV de %s (%s)",
                                cv["nombre"], type(e).__name__)
                    return e

            with ThreadPoolExecutor(
                    max_workers=min(CONCURRENCIA_ANALISIS, len(cvs)) or 1) as pool:
                evaluaciones = list(pool.map(analizar, cvs))

            fallos = [e for e in evaluaciones if isinstance(e, Exception)]
            if len(fallos) == len(evaluaciones):
                raise fallos[0]  # todos fallaron: se reporta el error del proveedor
            evaluaciones = [
                "No se pudo analizar este CV (el proveedor del modelo fallo). "
                "Evalualo como 'no informado' y marcalo para revision manual."
                if isinstance(e, Exception) else e
                for e in evaluaciones]
            if fallos:
                log.warning("[equipo] reclutador: %d de %d CVs no pudieron analizarse",
                            len(fallos), len(evaluaciones))
            log.info("[equipo] reclutador: %d CVs analizados individualmente",
                     len(evaluaciones) - len(fallos))

        pedido = (
            f"{_contexto_puesto(state)}\n\n"
            f"FICHAS DE EVALUACION DE LOS {len(evaluaciones)} CVS:\n{_fichas({**state, 'evaluaciones': evaluaciones})}\n\n"
            "Con estas fichas entrega la respuesta completa indicada en tu consigna: "
            "ranking de mejor a peor con puntaje 1-10 y justificacion citando evidencia, "
            "shortlist de los 3 mejores y puntos a profundizar en la entrevista tecnica."
        )
        # En rondas de ajuste, los mensajes humanos posteriores al inicial son el
        # feedback del supervisor humano que hay que incorporar.
        feedback = [m for m in state["messages"]
                    if isinstance(m, HumanMessage)][1:]
        respuesta = invocar_modelo(mensajes_para_modelo(
            [SystemMessage(sistema), HumanMessage(pedido), *feedback]),
            "sintesis del ranking")
        return {"messages": [AIMessage(content=respuesta.content, name="reclutador")],
                "evaluaciones": evaluaciones}

    return reclutador

def make_entrevistador(cfg: dict):
    sistema = f"Rol: {cfg['entrevistador_rol']}\n\n{cfg['entrevistador_prompt']}"

    def entrevistador(state: EstadoProceso) -> dict:
        log.info("[equipo] trabaja: entrevistador")
        shortlist = state["messages"][-1].content
        if not isinstance(shortlist, str):
            shortlist = str(shortlist)
        pedido = (
            f"{_contexto_puesto(state)}\n\n"
            f"SHORTLIST APROBADO:\n{shortlist}\n\n"
            f"FICHAS DE EVALUACION DE LOS CANDIDATOS:\n{_fichas(state)}\n\n"
            "Genera las preguntas personalizadas para cada candidato del shortlist "
            "aprobado, segun tu consigna."
        )
        respuesta = invocar_modelo(mensajes_para_modelo(
            [SystemMessage(sistema), HumanMessage(pedido)]),
            "generacion de preguntas")
        return {"messages": [AIMessage(content=respuesta.content, name="entrevistador")]}

    return entrevistador

def build_graph(cfg: dict):
    """cfg = {supervisor_prompt, reclutador_rol, reclutador_prompt,
              entrevistador_rol, entrevistador_prompt}"""

    def aprobacion(state: EstadoProceso) -> Command[Literal["entrevistador", "reclutador"]]:
        decision = interrupt({
            "pregunta": "Aprueba el shortlist? Responde 'si' o indica que ajustar.",
            "shortlist": state["messages"][-1].content,
        })
        if decision.strip().lower() in ("si", "sí", "yes", "s", "ok"):
            return Command(goto="entrevistador", update={"messages": []})
        vueltas = sum(1 for m in state["messages"]
                      if getattr(m, "name", None) == "reclutador")
        if vueltas >= MAX_AJUSTES:
            return Command(goto="entrevistador", update={"messages": []})
        return Command(
            goto="reclutador",
            update={"messages": [HumanMessage(
                content=f"El supervisor humano NO aprobo el shortlist. "
                        f"Ajustalo asi: {decision}")]},
        )

    members = ["reclutador", "entrevistador"]
    g = StateGraph(EstadoProceso)
    g.add_node("supervisor", make_supervisor(members, cfg["supervisor_prompt"]))
    g.add_node("reclutador", make_reclutador(cfg))
    g.add_node("entrevistador", make_entrevistador(cfg))
    g.add_node("aprobacion", aprobacion)

    g.add_edge(START, "supervisor")
    g.add_edge("reclutador", "aprobacion")
    g.add_edge("entrevistador", END)
    g.add_conditional_edges("supervisor",
                            lambda s: s["next"] if s["next"] in members else END)

    if os.getenv("DATABASE_URL", "").strip():
        return g.compile(checkpointer=postgres_checkpointer())
    conn = sqlite3.connect(CHECKPOINT_DB, check_same_thread=False)
    return g.compile(checkpointer=SqliteSaver(conn))

def mensaje_inicial(data: dict) -> HumanMessage:
    """Mensaje de arranque: contexto breve; los CVs viajan en el estado del grafo."""
    return HumanMessage(content=(
        f"POSICION: {data['puesto']}\n"
        f"CARACTERISTICAS DEL PUESTO: {data['caracteristicas']}\n\n"
        f"Se recibieron {len(data['cvs'])} CVs. El reclutador los evalua uno por uno "
        "y luego sintetiza el ranking y el shortlist."))
