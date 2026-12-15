import asyncio
import json
import os
import threading
import unittest
from html import escape
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

import httpx
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Command
from langchain_openai import ChatOpenAI
from openai import APITimeoutError, NotFoundError, PermissionDeniedError, RateLimitError
from pydantic import ValidationError

import api
import graph_factory


def usuario_con_sesion(username="ana"):
    uid = api.auth.crear_usuario(username, "secreto1")
    return uid, api.auth.crear_sesion(uid)


class PanelTests(unittest.TestCase):
    def setUp(self):
        api.auth.init_db(":memory:")
        _, token = usuario_con_sesion()
        self.client = TestClient(api.app)
        self.client.cookies.set("sesion", token)

    def test_panel_prefills_defaults_for_the_three_agents(self):
        response = self.client.get("/panel")
        self.assertEqual(response.status_code, 200)
        defaults = api.NuevoProceso(puesto="", caracteristicas="", cvs=[])
        for prefijo, agente in (("sup", "supervisor"), ("rec", "reclutador"), ("ent", "entrevistador")):
            with self.subTest(agente=agente):
                rol = escape(getattr(defaults, f"{agente}_rol"))
                prompt = escape(getattr(defaults, f"{agente}_prompt"))
                self.assertIn(f'id="{prefijo}-rol" value="{rol}"', response.text)
                self.assertRegex(response.text, rf'<textarea id="{prefijo}-prompt"[^>]*>')
                self.assertIn(f">{prompt}</textarea>", response.text)

    def test_panel_escapes_default_text_as_html(self):
        fields = api.NuevoProceso.model_fields
        rol = 'Rol "A" & "B"'
        prompt = 'Escribi <b>HTML</b> & texto.'
        with patch.object(fields["supervisor_rol"], "default", rol), \
             patch.object(fields["supervisor_prompt"], "default", prompt):
            response = self.client.get("/panel/")
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="sup-rol" value="Rol &quot;A&quot; &amp; &quot;B&quot;"', response.text)
        self.assertIn('>Escribi &lt;b&gt;HTML&lt;/b&gt; &amp; texto.</textarea>', response.text)


class SimulacionTests(unittest.TestCase):
    def setUp(self):
        api.auth.init_db(":memory:")
        _, token = usuario_con_sesion()
        self.client = TestClient(api.app)
        self.client.cookies.set("sesion", token)
        self.body = {"idioma": "en", "puesto": "Data Engineer",
                     "habilidades": "Python and collaboration", "turnos": []}

    def test_pagina_y_api_requieren_sesion(self):
        sin_sesion = TestClient(api.app)
        self.assertEqual(sin_sesion.get("/interviewer.html", follow_redirects=False).status_code, 307)
        self.assertEqual(sin_sesion.post("/simulacion/pregunta", json=self.body).status_code, 401)
        self.assertIn("/interviewer.html", self.client.get("/panel").text)
        self.assertEqual(self.client.get("/interviewer.html").status_code, 200)

    def test_pregunta_incluye_idioma_y_contexto_anterior(self):
        self.body["turnos"] = [{"pregunta": "First question?", "respuesta": "My answer"}]
        respuesta = api.PreguntaSimulacion(pregunta="What did you learn?")
        with patch("api.model") as mock_model:
            structured = mock_model.with_structured_output
            structured.return_value.invoke.return_value = respuesta
            result = self.client.post("/simulacion/pregunta", json=self.body)
        self.assertEqual(result.json(), {"pregunta": "What did you learn?"})
        mensajes = structured.return_value.invoke.call_args.args[0]
        self.assertIn("inglés", mensajes[0].content)
        self.assertIn("My answer", mensajes[1].content)

    def test_limites_informe_y_evidencia_insuficiente(self):
        self.assertEqual(self.client.post("/simulacion/informe", json=self.body).status_code, 400)
        self.body["turnos"] = [{"pregunta": f"Q{i}?", "respuesta": "Answer"} for i in range(4)]
        informe = api.InformeSimulacion(resumen="Practice feedback", criterios=[
            api.CriterioSimulacion(criterio="Python", puntaje=8, evidencia="Answer", sugerencia="Add detail"),
            api.CriterioSimulacion(criterio="Teamwork", puntaje=None, evidencia="Not discussed", sugerencia="Provide an example"),
        ])
        with patch("api.model") as mock_model:
            structured = mock_model.with_structured_output
            structured.return_value.invoke.return_value = informe
            result = self.client.post("/simulacion/informe", json=self.body)
        self.assertEqual(result.status_code, 200)
        self.assertIsNone(result.json()["criterios"][1]["puntaje"])
        self.assertEqual(self.client.post("/simulacion/pregunta", json=self.body).status_code, 400)
        self.body["turnos"].append({"pregunta": "Extra?", "respuesta": "Answer"})
        self.assertEqual(self.client.post("/simulacion/informe", json=self.body).status_code, 422)

    def test_datos_invalidos_y_fallo_del_proveedor(self):
        self.assertEqual(self.client.post("/simulacion/pregunta", json={**self.body, "puesto": "  "}).status_code, 422)
        with patch("api.model") as mock_model:
            mock_model.with_structured_output.side_effect = ValueError("error")
            self.assertEqual(self.client.post("/simulacion/pregunta", json=self.body).status_code, 502)
        with patch("api.model") as mock_model:
            structured = mock_model.with_structured_output
            structured.return_value.invoke.return_value = None
            self.assertEqual(self.client.post("/simulacion/pregunta", json=self.body).status_code, 502)

    def test_informe_reintenta_salida_invalida_sin_registrar_datos(self):
        self.body["turnos"] = [{"pregunta": f"Q{i}?", "respuesta": "Answer"} for i in range(4)]
        invalido = {"resumen": "texto privado", "criterios": [
            {"criterio": "Python", "puntaje": None, "evidencia": None, "sugerencia": "Practicar"},
            {"criterio": "Equipo", "puntaje": None, "evidencia": "Sin evidencia", "sugerencia": "Practicar"},
        ]}
        try:
            api.InformeSimulacion.model_validate(invalido)
        except ValidationError as exc:
            error = exc
        valido = api.InformeSimulacion.model_validate({
            **invalido, "criterios": [
                {**invalido["criterios"][0], "evidencia": "Sin evidencia"},
                invalido["criterios"][1],
            ],
        })
        with patch("api.model") as mock_model, self.assertLogs("uvicorn.error", level="WARNING") as logs:
            invoke = mock_model.with_structured_output.return_value.invoke
            invoke.side_effect = [error, valido]
            result = self.client.post("/simulacion/informe", json=self.body)
        self.assertEqual(result.status_code, 200)
        self.assertIsNone(result.json()["criterios"][0]["puntaje"])
        self.assertEqual(invoke.call_count, 2)
        self.assertIn("solo el puntaje puede ser null", invoke.call_args.args[0][0].content)
        self.assertNotIn("texto privado", "\n".join(logs.output))

    def test_informe_agota_reintentos_de_validacion(self):
        self.body["turnos"] = [{"pregunta": f"Q{i}?", "respuesta": "Answer"} for i in range(4)]
        try:
            api.InformeSimulacion.model_validate({"resumen": "texto privado", "criterios": []})
        except ValidationError as exc:
            error = exc
        with patch("api.model") as mock_model:
            invoke = mock_model.with_structured_output.return_value.invoke
            invoke.side_effect = error
            result = self.client.post("/simulacion/informe", json=self.body)
        self.assertEqual(result.status_code, 502)
        self.assertEqual(invoke.call_count, 3)


class ResumenTests(unittest.TestCase):
    def setUp(self):
        api.auth.init_db(":memory:")
        self.uid, token = usuario_con_sesion()
        self.estado = SimpleNamespace(
            values={"messages": [AIMessage(content=[{"type": "text", "text": "¿Cómo probás el código?"}])]},
            next=(),
        )
        self.proceso = {
            "graph": SimpleNamespace(get_state=lambda config: self.estado),
            "config": {},
            "puesto": "Diseño & Datos",
            "usuario_id": self.uid,
            "nombres": ["Ana", "Bruno", "Cecilia", "Daniel", "Eva"],
        }
        parche = patch.dict(api.PROCESOS, {"docx-test": self.proceso})
        parche.start()
        self.addCleanup(parche.stop)
        self.client = TestClient(api.app)
        self.client.cookies.set("sesion", token)
        self.url = "/procesos/docx-test/resumen"

    def test_descarga_word_con_mas_de_tres_seleccionados_y_resultado(self):
        r = self.client.post(self.url, json={"seleccion": [0, 2, 3, 4], "notas": "Primera línea\n<Segunda>"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], api.DOCX_MIME)
        with ZipFile(BytesIO(r.content)) as docx:
            self.assertIsNone(docx.testzip())
            documento = ElementTree.fromstring(docx.read("word/document.xml"))
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        parrafos = {p.findtext("w:r/w:t", namespaces=ns): p for p in documento.findall(".//w:p", ns)}
        self.assertNotIn("Bruno", parrafos)
        for texto in ("Resumen de selección: Diseño & Datos", "Primera línea", "<Segunda>", "¿Cómo probás el código?"):
            self.assertIn(texto, parrafos)
        for nombre in ("Ana", "Cecilia", "Daniel", "Eva"):
            self.assertIsNotNone(parrafos[nombre].find("w:r/w:rPr/w:b", ns))
            tamano = parrafos[nombre].find("w:r/w:rPr/w:sz", ns)
            self.assertGreater(int(tamano.get(f"{{{ns['w']}}}val")), 22)

    def test_rechaza_indices_invalidos_o_duplicados_y_permite_seleccion_vacia(self):
        for seleccion in ([-1], [5], [0, 0]):
            with self.subTest(seleccion=seleccion):
                self.assertEqual(self.client.post(self.url, json={"seleccion": seleccion}).status_code, 400)
        self.assertEqual(self.client.post(self.url, json={"seleccion": []}).status_code, 200)

    def test_no_descarga_resumen_antes_de_finalizar(self):
        self.estado.next = ("aprobacion",)
        self.assertEqual(self.client.post(self.url, json={"seleccion": [0]}).status_code, 409)

    def test_descargar_resumen_guarda_informe_del_usuario(self):
        r = self.client.post(self.url, json={"seleccion": [0, 2], "notas": "Nota"})
        self.assertEqual(r.status_code, 200)
        informes = api.auth.listar_informes(self.uid)
        self.assertEqual(len(informes), 1)
        self.assertEqual(informes[0]["puesto"], "Diseño & Datos")
        self.assertEqual(informes[0]["seleccion"], ["Ana", "Cecilia"])

    def test_resumen_requiere_sesion_y_propiedad(self):
        self.assertEqual(TestClient(api.app).post(self.url, json={"seleccion": []}).status_code, 401)
        _, otro_token = usuario_con_sesion("otro")
        cliente_otro = TestClient(api.app)
        cliente_otro.cookies.set("sesion", otro_token)
        self.assertEqual(cliente_otro.post(self.url, json={"seleccion": []}).status_code, 404)


class AnalisisTests(unittest.TestCase):
    def setUp(self):
        api.auth.init_db(":memory:")
        self.uid, token = usuario_con_sesion()
        self.estado = SimpleNamespace(
            values={"messages": [AIMessage(content="shortlist")],
                    "evaluaciones": ["Ficha de Ana: 9/10.", "Ficha de Bruno: 6/10."]},
            next=("aprobacion",),
        )
        self.proceso = {
            "graph": SimpleNamespace(get_state=lambda config: self.estado),
            "config": {},
            "puesto": "Backend Python",
            "usuario_id": self.uid,
            "nombres": ["Ana", "Bruno"],
        }
        parche = patch.dict(api.PROCESOS, {"ana-test": self.proceso})
        parche.start()
        self.addCleanup(parche.stop)
        self.client = TestClient(api.app)
        self.client.cookies.set("sesion", token)

    def test_lista_analisis_y_exporta_docx(self):
        r = self.client.get("/procesos/ana-test/analisis")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["analisis"], [
            {"nombre": "Ana", "ficha": "Ficha de Ana: 9/10."},
            {"nombre": "Bruno", "ficha": "Ficha de Bruno: 6/10."},
        ])

        r = self.client.get("/procesos/ana-test/analisis/1/docx")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], api.DOCX_MIME)
        self.assertIn("analisis-Bruno.docx", r.headers["content-disposition"])
        with ZipFile(BytesIO(r.content)) as docx:
            self.assertIsNone(docx.testzip())
            documento = docx.read("word/document.xml").decode()
        self.assertIn("Análisis de candidato: Bruno", documento)
        self.assertIn("Backend Python", documento)
        self.assertIn("Ficha de Bruno: 6/10.", documento)

    def test_docx_con_caracteres_no_latin1_en_nombre_de_archivo(self):
        iid = api.auth.guardar_informe(
            self.uid, "pid9", "DevOps Engineer — Cloud ✓", ["José 🧪"], "", "resultado")
        r = self.client.get(f"/informes/{iid}/docx")
        self.assertEqual(r.status_code, 200)
        disposicion = r.headers["content-disposition"]
        disposicion.encode("latin-1")  # el header debe ser latin-1
        self.assertIn('filename="DevOps Engineer Cloud.docx"', disposicion)

    def test_analisis_no_disponible_indice_invalido_y_aislamiento(self):
        self.estado.values["evaluaciones"] = None
        self.assertEqual(self.client.get("/procesos/ana-test/analisis").status_code, 409)
        self.estado.values["evaluaciones"] = ["Ficha de Ana: 9/10.", "Ficha de Bruno: 6/10."]
        self.assertEqual(self.client.get("/procesos/ana-test/analisis/5/docx").status_code, 404)
        self.assertEqual(self.client.get("/procesos/ana-test/analisis/-1/docx").status_code, 404)

        self.assertEqual(TestClient(api.app).get("/procesos/ana-test/analisis").status_code, 401)
        _, otro_token = usuario_con_sesion("otro")
        cliente_otro = TestClient(api.app)
        cliente_otro.cookies.set("sesion", otro_token)
        self.assertEqual(cliente_otro.get("/procesos/ana-test/analisis").status_code, 404)
        self.assertEqual(cliente_otro.get("/procesos/ana-test/analisis/0/docx").status_code, 404)


class AuthTests(unittest.TestCase):
    def setUp(self):
        api.auth.init_db(":memory:")
        self.client = TestClient(api.app)

    def test_registro_login_logout_y_errores(self):
        r = self.client.post("/registro", json={"username": "sofia", "password": "secreto1"})
        self.assertEqual(r.status_code, 201)
        self.assertIn("sesion", r.cookies)
        self.assertEqual(self.client.get("/me").json()["username"], "sofia")

        # duplicado y contraseña corta
        self.assertEqual(self.client.post(
            "/registro", json={"username": "sofia", "password": "otra_clave"}).status_code, 400)
        self.assertEqual(self.client.post(
            "/registro", json={"username": "nueva", "password": "123"}).status_code, 400)

        # logout y login con credenciales correctas/incorrectas
        self.assertEqual(self.client.post("/logout").status_code, 200)
        self.assertEqual(self.client.get("/me").status_code, 401)
        self.assertEqual(self.client.post(
            "/login", json={"username": "sofia", "password": "incorrecta"}).status_code, 401)
        self.assertEqual(self.client.post(
            "/login", json={"username": "sofia", "password": "secreto1"}).status_code, 200)
        self.assertEqual(self.client.get("/me").status_code, 200)

    def test_panel_y_api_requieren_sesion(self):
        self.assertEqual(self.client.get("/panel", follow_redirects=False).status_code, 307)
        self.assertEqual(self.client.get("/procesos/cualquiera").status_code, 401)
        self.assertEqual(self.client.post("/procesos", json={
            "puesto": "X", "caracteristicas": "Y", "cvs": [{"nombre": "A", "texto": "t"}]
        }).status_code, 401)

        usuario_con_sesion("maria")
        r = self.client.post("/login", json={"username": "maria", "password": "secreto1"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.client.get("/panel").status_code, 200)
        # ya logueada, /login redirige al panel
        self.assertEqual(self.client.get("/login", follow_redirects=False).status_code, 307)

    def test_informes_crud_y_aislamiento_por_usuario(self):
        uid, _ = usuario_con_sesion("ana")
        informe_id = api.auth.guardar_informe(
            uid, "pid123", "Backend Python", ["Ana", "Bruno"], "Notas", "Resultado del análisis")

        self.client.post("/login", json={"username": "ana", "password": "secreto1"})
        r = self.client.get("/informes")
        self.assertEqual(r.status_code, 200)
        [listado] = r.json()["informes"]
        self.assertEqual(listado["puesto"], "Backend Python")
        self.assertEqual(listado["seleccion"], ["Ana", "Bruno"])

        r = self.client.get(f"/informes/{informe_id}/docx")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], api.DOCX_MIME)
        with ZipFile(BytesIO(r.content)) as docx:
            self.assertIsNone(docx.testzip())
            documento = docx.read("word/document.xml").decode()
        self.assertIn("Backend Python", documento)
        self.assertIn("Resultado del análisis", documento)

        # otro usuario no ve ni puede borrar el informe
        usuario_con_sesion("otro")
        self.client.post("/login", json={"username": "otro", "password": "secreto1"})
        self.assertEqual(self.client.get("/informes").json()["informes"], [])
        self.assertEqual(self.client.get(f"/informes/{informe_id}/docx").status_code, 404)
        self.assertEqual(self.client.delete(f"/informes/{informe_id}").status_code, 404)

        # la dueña sí puede borrarlo
        self.client.post("/login", json={"username": "ana", "password": "secreto1"})
        self.assertEqual(self.client.delete(f"/informes/{informe_id}").status_code, 204)
        self.assertEqual(self.client.get("/informes").json()["informes"], [])


class BackgroundTests(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_free_tier_error_suggests_free_model(self):
        response = httpx.Response(
            403, request=httpx.Request("POST", "https://ai-gateway.vercel.sh/v1/chat/completions"))
        error = PermissionDeniedError(
            "Free tier users do not have access to this model", response=response, body=None)
        proc = {"graph": SimpleNamespace(invoke=lambda *args: (_ for _ in ()).throw(error)),
                "config": {}}
        api.PROCESOS["free-tier"] = proc
        self.addCleanup(api.PROCESOS.pop, "free-tier", None)
        with patch.object(api.log, "error"), \
             patch.object(api, "PROVIDER", "vercel_ai_gateway"), \
             patch.object(api, "model", SimpleNamespace(model_name="deepseek/deepseek-v4.1-flash-1017")):
            api._run_background(proc["graph"], proc=proc, pid="free-tier", fase="screening")
            for _ in range(100):
                if not proc["running"]:
                    break
                await asyncio.sleep(0.01)
        result = api._estado_actual(proc, "free-tier")
        self.assertIn("Vercel AI Gateway", result["error"])
        self.assertIn("reflection/beam-free", result["error"])

    async def test_process_reports_running_then_quota_error(self):
        release = threading.Event()
        response = httpx.Response(429, request=httpx.Request("POST", "https://example.invalid"))
        error = RateLimitError("You have no credits remaining", response=response, body=None)

        def invoke(*args):
            release.wait(timeout=5)
            raise error

        proc = {"graph": SimpleNamespace(invoke=invoke), "config": {}}
        api.PROCESOS["test"] = proc
        self.addCleanup(api.PROCESOS.pop, "test", None)
        with patch.object(api.log, "error"), patch.object(api, "PROVIDER", "groq"):
            api._run_background(proc["graph"], proc=proc, pid="test", fase="screening")
            self.assertEqual(api._estado_actual(proc, "test")["estado"], "trabajando")
            release.set()
            for _ in range(100):
                if not proc["running"]:
                    break
                await asyncio.sleep(0.01)
        result = api._estado_actual(proc, "test")
        self.assertEqual(result["estado"], "error")
        self.assertIn("Groq no tiene créditos", result["error"])
        self.assertFalse(result["pendiente_aprobacion"])

    async def test_timeout_during_interview_stops_running_and_reports_error(self):
        error = APITimeoutError(request=httpx.Request("POST", "https://example.invalid"))

        def invoke(*args):
            raise error

        proc = {"graph": SimpleNamespace(invoke=invoke), "config": {}}
        api.PROCESOS["interview"] = proc
        self.addCleanup(api.PROCESOS.pop, "interview", None)
        with self.assertLogs(api.log, level="INFO") as logs, \
             patch.object(api, "PROVIDER", "groq"):
            api._run_background(proc["graph"], proc=proc, pid="interview", fase="continuación")
            for _ in range(100):
                if not proc["running"]:
                    break
                await asyncio.sleep(0.01)
        result = api._estado_actual(proc, "interview")
        self.assertEqual(result["estado"], "error")
        self.assertIn("Groq tardó demasiado", result["error"])
        self.assertIn("Proceso interview", logs.output[-1])
        self.assertIn("APITimeoutError", logs.output[-1])

    def test_empty_checkpoint_is_not_a_success(self):
        for messages in ([], [HumanMessage(content="CV")]):
            graph = SimpleNamespace(get_state=lambda config: SimpleNamespace(
                values={"messages": messages}, next=()))
            snapshot = api._snapshot(graph, {})
            self.assertEqual(snapshot["estado"], "error")
            self.assertIsNone(snapshot["resultado"])

    async def test_model_not_found_reports_provider_and_model(self):
        for host, provider in (("api.groq.com", "Groq"), ("api.openai.com", "OpenAI")):
            response = httpx.Response(404, request=httpx.Request("POST", f"https://{host}/chat/completions"))
            error = NotFoundError("model not found", response=response, body=None)

            def invoke(*args):
                raise error

            proc = {"graph": SimpleNamespace(invoke=invoke), "config": {}}
            api.PROCESOS["missing-model"] = proc
            self.addCleanup(api.PROCESOS.pop, "missing-model", None)
            with patch.object(api.log, "error"), patch.object(api, "PROVIDER", "groq"), \
                 patch.object(api, "model", SimpleNamespace(model_name="llama-3.3-70b-versatile")):
                api._run_background(proc["graph"], proc=proc, pid="missing-model", fase="screening")
                for _ in range(100):
                    if not proc["running"]:
                        break
                    await asyncio.sleep(0.01)
                result = api._estado_actual(proc, "missing-model")
            self.assertEqual(result["estado"], "error")
            self.assertIn(provider, result["error"])
            self.assertIn("llama-3.3-70b-versatile", result["error"])
            self.assertIn("no tiene acceso", result["error"])


class GraphTests(unittest.TestCase):
    CFG = {"supervisor_prompt": "", "reclutador_rol": "", "reclutador_prompt": "",
           "entrevistador_rol": "", "entrevistador_prompt": ""}

    @staticmethod
    def entrada(cvs):
        return {"messages": [HumanMessage(content="inicio")],
                "puesto": "Dev", "caracteristicas": "Python", "cvs": cvs}

    def test_supervisor_route_survives_state_and_resume(self):
        class Router:
            def __init__(self):
                self.decisions = iter(["reclutador"])

            def invoke(self, messages):
                return graph_factory.RouteDecision(next=next(self.decisions))

        class FakeModel:
            def with_structured_output(self, schema, **kwargs):
                return Router()

            def invoke(self, messages):
                return AIMessage(content="Respuesta de prueba")

        with patch.object(graph_factory, "model", FakeModel()), \
             patch.object(graph_factory, "CHECKPOINT_DB", ":memory:"):
            graph = graph_factory.build_graph(self.CFG)
            config = {"configurable": {"thread_id": "test"}}
            graph.invoke(self.entrada([{"nombre": "Ana", "texto": "CV"}]), config)
            self.assertTrue(api._snapshot(graph, config)["pendiente_aprobacion"])
            graph.invoke(Command(resume="si"), config)
            snapshot = api._snapshot(graph, config)
            self.assertEqual(snapshot["estado"], "finalizado")
            self.assertEqual(snapshot["resultado"], "Respuesta de prueba")

    def test_reclutador_analiza_cada_cv_por_separado_y_reutiliza_fichas(self):
        llamadas = []

        class Router:
            def invoke(self, messages):
                llamadas.append(("router", messages))
                return graph_factory.RouteDecision(next="reclutador")

        class FakeModel:
            def with_structured_output(self, schema, **kwargs):
                return Router()

            def invoke(self, messages):
                llamadas.append(("chat", messages))
                return AIMessage(content=f"respuesta {len(llamadas)}")

        cvs = [{"nombre": nombre, "texto": f"CV de {nombre}"}
               for nombre in ("Ana", "Bruno", "Cecilia")]
        with patch.object(graph_factory, "model", FakeModel()), \
             patch.object(graph_factory, "CHECKPOINT_DB", ":memory:"):
            graph = graph_factory.build_graph(self.CFG)
            config = {"configurable": {"thread_id": "test-map-reduce"}}
            graph.invoke(self.entrada(cvs), config)

            # 1 ruteo + 1 analisis por CV + 1 sintesis del ranking
            self.assertEqual(len(llamadas), 5)
            chats = [mensajes for tipo, mensajes in llamadas if tipo == "chat"]
            textos = ["\n".join(str(m.content) for m in mensajes) for mensajes in chats]
            for i, cv in enumerate(cvs):
                with self.subTest(cv=cv["nombre"]):
                    self.assertIn(f"CV DE {cv['nombre']}", textos[i])
                    self.assertIn(cv["texto"], textos[i])
                    # Ningun analisis individual recibe el CV de otro candidato
                    for otro in cvs:
                        if otro is not cv:
                            self.assertNotIn(otro["texto"], textos[i])
            # La sintesis trabaja con las fichas, no con los CVs crudos
            self.assertIn("FICHAS DE EVALUACION", textos[-1])
            for cv in cvs:
                self.assertNotIn(cv["texto"], textos[-1])

            # Un ajuste re-sintetiza sin volver a analizar los CVs
            graph.invoke(Command(resume="ponderar mas el ingles"), config)
            self.assertEqual(len(llamadas), 6)
            self.assertIn("ponderar mas el ingles", "\n".join(
                str(m.content) for m in llamadas[-1][1]))

            graph.invoke(Command(resume="si"), config)
            self.assertEqual(api._snapshot(graph, config)["estado"], "finalizado")

    def test_reintenta_tras_timeout_y_tolera_cv_fallido(self):
        llamadas = []
        timeout = APITimeoutError(request=httpx.Request("POST", "https://example.invalid"))

        class Router:
            def invoke(self, messages):
                return graph_factory.RouteDecision(next="reclutador")

        class FakeModel:
            def with_structured_output(self, schema, **kwargs):
                return Router()

            def invoke(self, messages):
                texto = "\n".join(str(m.content) for m in messages)
                llamadas.append(texto)
                if "CV DE Bruno" in texto:
                    raise timeout  # este CV falla siempre
                if len(llamadas) == 1:
                    raise timeout  # el primer analisis falla una vez y luego responde
                return AIMessage(content="respuesta ok")

        cvs = [{"nombre": nombre, "texto": f"CV de {nombre}"} for nombre in ("Ana", "Bruno")]
        with patch.object(graph_factory, "model", FakeModel()), \
             patch.object(graph_factory, "CHECKPOINT_DB", ":memory:"), \
             patch.object(graph_factory, "REINTENTO_ESPERA_BASE", 0):
            graph = graph_factory.build_graph(self.CFG)
            config = {"configurable": {"thread_id": "test-reintentos"}}
            graph.invoke(self.entrada(cvs), config)

            # El CV de Ana se reintento y el de Bruno agoto los 3 intentos
            self.assertEqual(sum("CV DE Bruno" in texto for texto in llamadas),
                             graph_factory.INTENTOS_LLM)
            estado = graph.get_state(config)
            evaluaciones = estado.values.get("evaluaciones", [])
            self.assertEqual(len(evaluaciones), 2)
            self.assertTrue(any("No se pudo analizar" in e for e in evaluaciones))
            self.assertTrue(api._snapshot(graph, config)["pendiente_aprobacion"])

    def test_error_si_fallan_todos_los_cvs(self):
        timeout = APITimeoutError(request=httpx.Request("POST", "https://example.invalid"))

        class Router:
            def invoke(self, messages):
                return graph_factory.RouteDecision(next="reclutador")

        class FakeModel:
            def with_structured_output(self, schema, **kwargs):
                return Router()

            def invoke(self, messages):
                raise timeout

        cvs = [{"nombre": nombre, "texto": f"CV de {nombre}"} for nombre in ("Ana", "Bruno")]
        with patch.object(graph_factory, "model", FakeModel()), \
             patch.object(graph_factory, "CHECKPOINT_DB", ":memory:"), \
             patch.object(graph_factory, "REINTENTO_ESPERA_BASE", 0):
            graph = graph_factory.build_graph(self.CFG)
            config = {"configurable": {"thread_id": "test-todos-fallan"}}
            with self.assertRaises(APITimeoutError):
                graph.invoke(self.entrada(cvs), config)

    def test_groq_graph_uses_compatible_requests(self):
        requests = []
        routes = iter(["reclutador"])

        def respond(request):
            payload = json.loads(request.content)
            requests.append((request, payload))
            if "tools" in payload:
                decision = next(routes)
                message = {
                    "role": "assistant", "content": None,
                    "tool_calls": [{"id": "call_1", "type": "function",
                                    "function": {"name": "RouteDecision",
                                                 "arguments": json.dumps({"next": decision})}}],
                }
                reason = "tool_calls"
            else:
                message = {"role": "assistant", "content": "Respuesta de prueba"}
                reason = "stop"
            return httpx.Response(200, json={
                "id": "test", "object": "chat.completion", "created": 0,
                "model": "llama-3.3-70b-versatile",
                "choices": [{"index": 0, "message": message, "finish_reason": reason}],
            })

        client = httpx.Client(transport=httpx.MockTransport(respond))
        self.addCleanup(client.close)
        model = ChatOpenAI(model="llama-3.3-70b-versatile", api_key="test-key",
                           base_url="https://api.groq.com/openai/v1", http_client=client)
        cfg = {"supervisor_prompt": "", "reclutador_rol": "", "reclutador_prompt": "",
               "entrevistador_rol": "", "entrevistador_prompt": ""}
        with patch.object(graph_factory, "PROVIDER", "groq"), \
             patch.object(graph_factory, "model", model), \
             patch.object(graph_factory, "CHECKPOINT_DB", ":memory:"):
            graph = graph_factory.build_graph(cfg)
            config = {"configurable": {"thread_id": "test-groq"}}
            graph.invoke({"messages": [HumanMessage(content="CV ficticio")],
                          "puesto": "Dev", "caracteristicas": "Python",
                          "cvs": [{"nombre": "Ana", "texto": "CV de Ana"}]}, config)
            self.assertTrue(api._snapshot(graph, config)["pendiente_aprobacion"])
            graph.invoke(Command(resume="si"), config)
            self.assertEqual(api._snapshot(graph, config)["estado"], "finalizado")

        # ruteo del supervisor + analisis del CV + sintesis del ranking + entrevistador
        self.assertEqual(len(requests), 4)
        for request, payload in requests:
            self.assertEqual(str(request.url), "https://api.groq.com/openai/v1/chat/completions")
            self.assertEqual(request.headers["authorization"], "Bearer test-key")
            self.assertEqual(payload["model"], "llama-3.3-70b-versatile")
            self.assertTrue(all("name" not in message for message in payload["messages"]))
            self.assertNotIn("response_format", payload)

    def test_provider_configuration(self):
        with patch.object(graph_factory, "PROVIDER", "groq"), \
             patch.dict(os.environ, {"GROQ_API_KEY": "", "MODEL": "llama-3.3-70b-versatile"}):
            with self.assertRaisesRegex(ValueError, "GROQ_API_KEY"):
                graph_factory.build_model()
        with patch.object(graph_factory, "PROVIDER", "vercel_ai_gateway"), \
             patch.dict(os.environ, {
                 "VERCEL_AI_GATEWAY_API_KEY": "test-key",
                 "AI_GATEWAY_API_KEY": "",
                 "MODEL": "reflection/beam-free",
             }):
            model = graph_factory.build_model()
            self.assertEqual(model.model_name, "reflection/beam-free")
            self.assertEqual(model.openai_api_base, "https://ai-gateway.vercel.sh/v1")
            self.assertEqual(model.openai_api_key.get_secret_value(), "test-key")
        with patch.object(graph_factory, "PROVIDER", "desconocido"):
            with self.assertRaisesRegex(ValueError, "PROVIDER no admitido"):
                graph_factory.build_model()
        with patch.object(graph_factory, "PROVIDER", "openai"), \
             patch.dict(os.environ, {"OPENAI_API_KEY": "test-key", "MODEL": "gpt-5-mini"}):
            self.assertEqual(graph_factory.build_model().model_name, "gpt-5-mini")


if __name__ == "__main__":
    unittest.main()
