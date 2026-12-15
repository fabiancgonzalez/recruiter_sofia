# Reclutador multiagente v2 (LangGraph + FastAPI)

Equipo: Supervisor Recruiter -> Reclutador (screening CVs vs puesto)
-> [pausa humana: aprobar shortlist] -> Entrevistador (preguntas
personalizadas por candidato) -> fin.

El screening usa un esquema map-reduce para no saturar el contexto del
modelo: el reclutador analiza cada CV en una llamada individual (hasta 15
CVs, con concurrencia limitada configurable via `CONCURRENCIA_ANALISIS`,
por defecto 4) y redacta una ficha breve por candidato; luego sintetiza el
ranking y el shortlist a partir de esas fichas, sin reenviar los CVs
crudos. Las fichas quedan en el estado del grafo: si el humano pide
ajustes, no se vuelven a analizar los CVs. El entrevistador trabaja sobre
el shortlist aprobado y las fichas. Asi, las caracteristicas del puesto
pueden tener miles de caracteres y los CVs pueden ser largos sin superar
los limites del proveedor.

Cada llamada al modelo tiene un timeout de 120 segundos
(`MODEL_TIMEOUT_SECONDS`) y se reintenta hasta 3 veces con espera
progresiva ante timeouts o limites de velocidad transitorios
(`INTENTOS_LLM`, `REINTENTO_ESPERA_BASE`). Si el analisis de un CV falla
definitivamente, el proceso continua con el resto y marca ese CV para
revision manual; solo se reporta error si fallan todos.

## Cuentas e informes guardados
La app pide iniciar sesion (`/login`, con opcion de crear cuenta) para usar
el panel y la API. Las contraseñas se guardan hasheadas con PBKDF2 y la
sesion viaja en una cookie httponly de 7 dias (`SESION_DIAS`). Con
`DATABASE_URL`, usuarios, sesiones, procesos, checkpoints, informes,
entrevistas y grabaciones se guardan en PostgreSQL. Sin esa variable, para
desarrollo local se usa SQLite (`APP_DB` y `CHECKPOINT_DB`).

Cada proceso pertenece al usuario que lo inicio: nadie puede ver ni
continuar el proceso de otra cuenta. Los procesos se pueden abrir desde
«Mis procesos guardados»; las selecciones, descartes y notas de revisión se
guardan mientras se trabaja. Al descargar el resumen en Word, el
informe (puesto, candidatos seleccionados, notas y resultado) queda
guardado automaticamente y se puede consultar, volver a descargar o
eliminar desde «Mis informes guardados» en el panel.

Roles y prompts de los 3 agentes editables desde el panel; el grafo se
construye dinamico por proceso con build_graph(cfg). El supervisor enruta
al inicio; al terminar el entrevistador, no se vuelve a consultar al supervisor.
Al abrir `/panel`, los campos se precargan con los valores por defecto de
`NuevoProceso` en `api.py`. Los cambios del formulario se aplican solo al
proceso que se inicia con ellos.

## Simulador de entrevistas

Desde el panel, abrí «Simulador de entrevistas» para practicar cuatro preguntas
en español o inglés sobre un puesto y sus habilidades. El modelo configurado
genera cada pregunta con el contexto de la conversación y, al finalizar, una
devolución por criterio con evidencia, sugerencia y puntaje de 0 a 10; si no
hay evidencia suficiente, el criterio queda sin puntaje. Es una herramienta de
práctica orientativa, no una evaluación validada ni una decisión de contratación.

Se requiere una cuenta y un proveedor de IA configurado. El puesto, habilidades
y respuestas se envían a ese proveedor; evitá cargar datos sensibles. La
conversación, los borradores, el informe y las grabaciones se guardan por
usuario y se pueden abrir o eliminar desde «Mis entrevistas guardadas».
Los borradores se guardan mientras se escribe; esperá a que termine el guardado
antes de cerrar la página. No se crean invitaciones ni vínculos con procesos o CVs.
Podés escribir o usar el dictado si tu navegador lo admite; el reconocimiento
puede enviar audio al proveedor del navegador y requiere permiso de micrófono
y un contexto seguro (HTTPS o localhost). «Grabar respuesta» es independiente
del dictado: al detener la grabación se almacena el audio en la base de datos
(hasta 10 MB por grabación); el botón indica si falla y permite reintentar.
Solo grabá con conocimiento y consentimiento de la persona participante.
El botón para escuchar utiliza las voces disponibles en el dispositivo y no
clona ni utiliza `voz\sofiavoice.mp3`.

## Instalación

Desde la raíz del proyecto, en **Windows (PowerShell)**:

```powershell
py -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
& .\.venv\Scripts\python.exe -m uvicorn api:app --reload --port 8000
```

Si ya tenés el entorno y las dependencias instaladas, ejecutá solo la última
línea. `-m uvicorn` evita usar `uvicorn.exe`, que puede quedar apuntando a una
ruta anterior si se movió el entorno virtual.

En **Linux o macOS**:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m uvicorn api:app --reload --port 8000
```

## Despliegue en Railway
Usá la raíz de este repositorio como Root Directory del servicio y Railpack
como builder. `railpack.json` define el arranque de FastAPI con:

    python -m uvicorn api:app --host 0.0.0.0 --port $PORT

Railway proporciona `PORT`. No uses `--reload`, varios workers ni varias
réplicas: la ejecución de cada proceso activo se mantiene en memoria.
Si configuraste un Start Command manual en Railway, borralo para usar el del
repositorio o reemplazalo por el comando anterior.

1. En el proyecto Railway, agregá un servicio **PostgreSQL** desde **+ New**.
2. En las variables del servicio de la aplicación, agregá `DATABASE_URL` como
   referencia al servicio de base de datos, por ejemplo
   `${{Postgres.DATABASE_URL}}` si el servicio se llama `Postgres`. Usá la URL
   privada de Railway; no publiques la contraseña ni la compartas por chat.
3. Configurá `PROVIDER`, `MODEL` y la clave del proveedor elegido (ver la
   sección siguiente). Subí estos cambios al repositorio conectado y volvé a
   desplegar. Generá un dominio público y abrí `/panel`.
4. La base PostgreSQL comienza vacía: registrá una cuenta nueva. No se
   importan ni eliminan los datos SQLite anteriores automáticamente.

La aplicación crea las tablas y los checkpoints al iniciar o al utilizar el
grafo. En Railway, si falta `DATABASE_URL`, falla explícitamente al arrancar
en vez de guardar datos en el disco efímero. Activá copias de seguridad de
PostgreSQL y revisá sus costos y la capacidad del volumen, especialmente
porque las grabaciones ocupan espacio.

Si una etapa no termina, abrí **Deploy Logs** del servicio y buscá `Proceso`
o el ID que muestra el panel. El servidor registra el inicio, la duración y
el tipo de fallo de cada etapa, sin incluir CVs ni claves. Las solicitudes
al modelo tienen un timeout de 120 segundos y se reintentan ante timeouts
o límites de velocidad transitorios (ver la sección anterior).

Los procesos pausados o finalizados se pueden volver a abrir después de un
reinicio. Si el servidor se reinicia mientras una etapa está ejecutándose,
esa etapa se marca como interrumpida y debe iniciarse un proceso nuevo; no se
reanuda automáticamente.

## Deteccion de FastAPI en Vercel
`pyproject.toml` declara `api:app` como entrypoint para evitar el error
`FASTAPI_ENTRYPOINT_NOT_FOUND`. Usá la raíz del repositorio como Root Directory
y el preset FastAPI. Las dependencias siguen en `requirements.txt`.

Esto corrige la detección, pero no adapta el flujo completo a Vercel Functions:
los procesos activos viven en memoria y pueden perderse o no estar disponibles
en otra instancia; el trabajo en segundo plano no tiene garantizada su
continuidad después de responder. SQLite tampoco puede escribirse en el
directorio de la aplicación; `/tmp` es temporal y no compartido.
Para producción con la arquitectura actual, usá Railway. Vercel AI Gateway
puede utilizarse desde Railway sin desplegar la aplicación en Vercel.

## Proveedor del modelo
Configurá uno de estos proveedores en `.env` y reiniciá el servidor al cambiarlo:

Para usar Vercel AI Gateway:

    PROVIDER=vercel_ai_gateway
    VERCEL_AI_GATEWAY_API_KEY=tu_clave_de_vercel_ai_gateway
    MODEL=reflection/beam-free

También se acepta el nombre estándar `AI_GATEWAY_API_KEY`.
`reflection/beam-free` es un modelo del nivel gratuito con soporte para
herramientas y salida estructurada. Otros modelos pueden requerir créditos.

Para usar Groq directamente:

    PROVIDER=groq
    GROQ_API_KEY=tu_clave_de_groq
    MODEL=llama-3.3-70b-versatile

Para usar OpenAI:

    PROVIDER=openai
    OPENAI_API_KEY=tu_clave_de_openai
    MODEL=gpt-5-mini

Definí `MODEL` una sola vez: debe ser compatible con el proveedor elegido.
Por defecto se usa OpenAI. No compartas ni subas las claves al repositorio.
Los CVs y los datos del puesto se envían al proveedor seleccionado para su análisis.
El acceso a Llama 3.3 depende de los permisos y límites de tu cuenta de Groq.
Al iniciar, el servidor muestra el proveedor y el modelo efectivos, sin mostrar
claves. Si el modelo devuelve 404, verificá esos valores y la disponibilidad
del modelo en tu cuenta. Las variables del entorno tienen prioridad sobre `.env`.

## Uso
    http://localhost:8000/panel
    0. crear cuenta o iniciar sesion (redirige a /login si no hay sesion)
    1. editar roles/prompts del supervisor, recruiter y entrevistador
    2. completar puesto y caracteristicas
    3. cargar hasta 15 CVs: pegar texto, subir .txt/.md, o subir PDF
       (extraccion con pypdf via POST /cvs/pdf)
    4. iniciar -> revisar el análisis y seleccionar uno o más candidatos en la grilla,
       sin límite. La papelera quita de la grilla sin borrar el CV ni alterar el análisis.
       Con «Ver análisis» se abre la ficha completa de cada candidato y se puede
       exportar en Word para justificar la decisión
    5. opcionalmente abrir un borrador de correo o un evento editable de
       Google Calendar; completar destinatario o fecha y confirmar manualmente
    6. aprobar shortlist o pedir ajustes -> ver preguntas y candidatos seleccionados.
       Descargar resumen en Word guarda la selección, las notas y el resultado generado
       como «Nombre del puesto - AAAA-MM-DD.docx» y además deja el informe guardado
       en «Mis informes guardados» para consultarlo o re-descargarlo después

## API
    POST /registro /login /logout   autenticacion (cookie de sesion)
    GET  /me                        usuario actual
    POST /procesos            crear proceso (JSON, ver api.py)
    POST /cvs/pdf             multipart files=[pdf...] -> [{nombre, texto}]
    GET  /procesos/{pid}      estado / shortlist / resultado
    POST /procesos/{pid}/respuesta   {"respuesta": "si" | "ajustes..."}
    POST /procesos/{pid}/resumen     {"seleccion": [0, ...], "notas": "..."} -> .docx
    GET  /procesos/{pid}/analisis           fichas de evaluacion por candidato
    GET  /procesos/{pid}/analisis/{i}/docx  ficha de un candidato en Word
    GET  /informes            informes guardados del usuario
    GET  /informes/{id}/docx  re-descargar un informe guardado
    DELETE /informes/{id}     eliminar un informe guardado

Para descargar el resumen por API, el proceso debe haber finalizado. `seleccion`
contiene índices de los CVs cargados (el primero es 0); también puede estar vacía.

## Notas
- PDFs escaneados (sin capa de texto) dan error 400 con mensaje claro.
- Maximo 15 CVs por proceso (POST /procesos devuelve 400 si se supera).
- Checkpoints por thread_id en PostgreSQL o SQLite local; las fichas
  de evaluacion de cada CV tambien quedan guardadas.
- Si OpenAI informa que no hay créditos, revisá la facturación de la cuenta
  utilizada por `OPENAI_API_KEY` y reiniciá el proceso desde el panel.
  Los CVs y la configuración permanecen cargados al volver a editar.
- Groq también puede informar errores de autenticación, permisos o límites de
  solicitudes; revisá la cuenta y el modelo configurado antes de reintentar.
- La selección en la grilla es manual. Los borradores incluyen los nombres,
  el puesto y las notas que ingreses, pero no los CVs ni el análisis completo.


npx vercel@latest ai-gateway setup