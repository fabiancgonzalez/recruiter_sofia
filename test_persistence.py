import os
import tempfile
import unittest
import uuid
import json
from unittest.mock import patch

from fastapi.testclient import TestClient
from types import SimpleNamespace

import api
import auth


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database_url = os.getenv("TEST_DATABASE_URL")
        self.env = patch.dict(os.environ, {"DATABASE_URL": self.database_url or ""})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.path = None if self.database_url else os.path.join(self.temp.name, "test.sqlite")
        auth.init_db(self.path)
        self.addCleanup(lambda: auth.db.close())
        self.uid = auth.crear_usuario("user" + uuid.uuid4().hex[:12], "password")
        self.other = auth.crear_usuario("other" + uuid.uuid4().hex[:12], "password")
        self.client = TestClient(api.app)
        self.client.cookies.set("sesion", auth.crear_sesion(self.uid))
        self.other_client = TestClient(api.app)
        self.other_client.cookies.set("sesion", auth.crear_sesion(self.other))
        self.initial = {"datos": {"idioma": "es", "puesto": "Backend",
                                  "habilidades": "Python", "turnos": []}}

    def test_interview_audio_and_draft_survive_reconnect_and_are_private(self):
        created = self.client.post("/simulaciones", json=self.initial)
        self.assertEqual(created.status_code, 201)
        sid = created.json()["id"]
        snapshot = {**self.initial, "pregunta_actual": "¿Experiencia?",
                    "borrador": "Mi experiencia", "version": 1}
        self.assertEqual(self.client.put(f"/simulaciones/{sid}", json=snapshot).json()["version"], 2)
        self.assertEqual(self.client.put(f"/simulaciones/{sid}", json=snapshot).status_code, 409)
        audio = self.client.post(f"/simulaciones/{sid}/grabaciones", data={"turno": "1"},
                                 files={"archivo": ("respuesta.webm", b"audio-de-prueba", "audio/webm")})
        self.assertEqual(audio.status_code, 201)
        aid = audio.json()["id"]
        self.assertEqual(self.other_client.get(f"/simulaciones/{sid}").status_code, 404)
        self.assertEqual(self.other_client.get(f"/simulaciones/{sid}/grabaciones/{aid}").status_code, 404)
        self.assertEqual(self.other_client.delete(f"/simulaciones/{sid}").status_code, 404)
        auth.init_db(self.path)
        saved = self.client.get(f"/simulaciones/{sid}")
        self.assertEqual(saved.json()["borrador"], "Mi experiencia")
        self.assertEqual(saved.json()["grabaciones"], [{"id": aid, "turno": 1}])
        self.assertEqual(self.client.get(f"/simulaciones/{sid}/grabaciones/{aid}").content, b"audio-de-prueba")
        self.assertEqual(self.client.delete(f"/simulaciones/{sid}").status_code, 204)
        self.assertEqual(self.client.get(f"/simulaciones/{sid}/grabaciones/{aid}").status_code, 404)

    def test_invalid_audio_and_cross_user_updates_are_rejected(self):
        sid = self.client.post("/simulaciones", json=self.initial).json()["id"]
        self.assertEqual(self.other_client.put(f"/simulaciones/{sid}",
                         json={**self.initial, "version": 1}).status_code, 404)
        self.assertEqual(self.client.post(f"/simulaciones/{sid}/grabaciones", data={"turno": "5"},
                         files={"archivo": ("x", b"a", "audio/webm")}).status_code, 400)
        self.assertEqual(self.client.post(f"/simulaciones/{sid}/grabaciones", data={"turno": "1"},
                         files={"archivo": ("x", b"a", "text/html")}).status_code, 400)

    def test_process_metadata_restores_after_restart(self):
        pid = str(uuid.uuid4())
        metadata = {"cfg": {"reclutador_rol": "Recruiter"}, "config": {"configurable": {"thread_id": pid}},
                    "puesto": "Backend", "nombres": ["Ana"]}
        with auth.db.transaction() as conn:
            conn.execute("INSERT INTO procesos_guardados(pid, usuario_id, datos, estado, creado_en) VALUES (?,?,?,?,?)",
                         (pid, self.uid, json.dumps(metadata), "listo", auth._ahora().isoformat()))
        fake_graph = SimpleNamespace(get_state=lambda config: SimpleNamespace(
            values={"messages": []}, next=("aprobacion",)))
        with patch.object(api, "build_graph", return_value=fake_graph):
            self.assertEqual(self.other_client.get(f"/procesos/{pid}").status_code, 404)
            result = self.client.get(f"/procesos/{pid}")
            self.assertEqual(result.status_code, 200)
            self.assertTrue(result.json()["pendiente_aprobacion"])
            self.assertEqual(self.other_client.get(f"/procesos/{pid}").status_code, 404)
            revision = {"seleccion": [0], "descartados": [], "notas": "Entrevistar"}
            self.assertEqual(self.client.put(f"/procesos/{pid}/revision", json=revision).status_code, 200)
            self.assertEqual(self.other_client.get(f"/procesos/{pid}/revision").status_code, 404)
            self.assertEqual(self.client.put(f"/procesos/{pid}/revision",
                             json={**revision, "descartados": [0]}).status_code, 400)
            auth.init_db(self.path)
            self.assertEqual(self.client.get(f"/procesos/{pid}/revision").json(), revision)
        api.PROCESOS.pop(pid, None)

    @unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "Requiere PostgreSQL aislado de prueba")
    def test_postgres_graph_checkpoint_can_be_reopened(self):
        from langchain_core.messages import AIMessage, HumanMessage
        from langgraph.graph import END, START, MessagesState, StateGraph
        import graph_factory

        builder = StateGraph(MessagesState)
        builder.add_node("answer", lambda state: {"messages": [AIMessage(content="guardado")]})
        builder.add_edge(START, "answer")
        builder.add_edge("answer", END)
        checkpointer = graph_factory.postgres_checkpointer()
        config = {"configurable": {"thread_id": str(uuid.uuid4())}}
        builder.compile(checkpointer=checkpointer).invoke(
            {"messages": [HumanMessage(content="hola")]}, config)
        state = builder.compile(checkpointer=checkpointer).get_state(config)
        self.assertEqual(state.values["messages"][-1].content, "guardado")
