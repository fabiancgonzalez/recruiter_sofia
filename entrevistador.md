Usar una foto estática de Sofía (con un indicador visual o pulso animado cuando habla) más voz bilingüe es la arquitectura más rápida, estable y económica, ideal para correr al 100% en un VPS económico de Hostinger (como KVM 1 o KVM 2) sin GPU y con latencia mínima.

Arquitectura recomendada (100% ligera para tu VPS)

Al eliminar el renderizado de video, todo el flujo se reduce a audio y texto en tiempo real sobre tu stack actual de FastAPI + LangGraph:
1. Interfaz del candidato (Frontend):
	• Una pantalla limpia con la foto de Sofía, un halo/onda de audio animado con CSS/Web Audio API que reacciona al volumen de su voz, y subtítulos en vivo.
	• Selector de idioma (Español / Inglés) antes de iniciar la entrevista.
2. Escuchar al candidato (STT - Speech-to-Text):
	• Usar Groq API (whisper-large-v3-turbo). Como ya tienes integrado Groq en recruiter_sofia, es ultrarrápido (transcribe en milisegundos) y prácticamente gratuito en su capa libre/económica.
3. Cerebro conversacional (LangGraph):
	• Un nuevo subgrafo o nodo en graph_factory.py que recibe las preguntas generadas para ese candidato, mantiene el historial de la charla en SQLite y decide si hacer una repregunta o avanzar a la siguiente, respetando el idioma elegido.
4. Voz de Sofía (TTS - Text-to-Speech):
	• Opción gratuita y de gran calidad: La librería edge-tts en Python (voces neuronales de Microsoft Azure sin costo ni API key, como es-AR-ElenaNeural / es-MX-DaliaNeural para español y en-US-AvaNeural / en-US-JennyNeural para inglés). Corre directo en tu VPS de Hostinger en menos de 400 ms.

Flujo de integración en tu código actual


Paso	Componente en recruiter_sofia	Qué hace exactamente
1. Invitación	api.py + reclutador.sqlite	Al aprobar el shortlist, generas un token único por candidato (ej. /entrevista/{token}).
2. Sala de voz	frontend/ (HTML/JS o React)	Muestra la foto de Sofía, captura el micrófono (MediaRecorder) cuando el candidato habla y reproduce el MP3 que devuelve el backend.
3. Turno de IA	POST /entrevista/{token}/turno	Recibe el audio del candidato -> Groq Whisper lo pasa a texto -> LangGraph genera la respuesta -> edge-tts devuelve el audio MP3 + texto.
4. Cierre y reporte	Nodo evaluador en graph_factory.py	Al terminar las preguntas, evalúa todas las respuestas frente al CV y guarda el puntaje y resumen en informes para descargarlo en Word.
