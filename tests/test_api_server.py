import threading
import time
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from src.api.server import create_app
from src.tools.app_launcher import open_application


def _make_mock_brain() -> MagicMock:
    brain = MagicMock()
    brain.provider = "gemini"
    brain.gemini_model = "gemini-3.8-flash"
    brain.groq_model = "llama-3.3-70b-versatile"
    brain.think.side_effect = lambda msg: f"Resposta simulada para: {msg}"
    return brain


def test_api_rejects_missing_or_invalid_bearer_token(monkeypatch):
    monkeypatch.setenv("JARVIS_API_TOKEN", "super_secret_token_123")
    app = create_app(brain=_make_mock_brain())

    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 401
        bad_headers = {"Authorization": "Bearer wrong_token"}
        assert client.get("/api/health", headers=bad_headers).status_code == 403
        assert client.post("/api/chat", json={"message": "oi"}, headers=bad_headers).status_code == 403


def test_api_chat_reset_health_and_pwa_routes(monkeypatch):
    monkeypatch.setenv("JARVIS_API_TOKEN", "super_secret_token_123")
    mock_brain = _make_mock_brain()
    app = create_app(brain=mock_brain)
    headers = {"Authorization": "Bearer super_secret_token_123"}

    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert client.get("/manifest.json").status_code == 200
        assert client.get("/sw.js").status_code == 200

        health_res = client.get("/api/health", headers=headers)
        assert health_res.status_code == 200
        assert health_res.json()["status"] == "ok"

        chat_res = client.post("/api/chat", json={"message": "status do sistema"}, headers=headers)
        assert chat_res.status_code == 200
        body = chat_res.json()
        assert body["reply"] == "Resposta simulada para: status do sistema"
        assert body["provider"] == "gemini"

        reset_res = client.post("/api/reset", headers=headers)
        assert reset_res.status_code == 200
        mock_brain.reset_memory.assert_called_once()


def test_api_remote_timed_approval_flow(monkeypatch, tmp_path):
    db_file = tmp_path / "api_remote_sec.db"
    monkeypatch.setenv("JARVIS_API_TOKEN", "super_secret_token_123")
    monkeypatch.setenv("SECURITY_DB_PATH", str(db_file))
    monkeypatch.setattr("src.tools.security_store.DEFAULT_DB_PATH", db_file, raising=False)
    monkeypatch.setattr(
        "src.tools.app_launcher._resolve_safe_executable",
        lambda name: r"C:\Apps\demo_remote_app.exe",
    )
    monkeypatch.setattr("subprocess.Popen", MagicMock())

    app = create_app(brain=_make_mock_brain(), approval_timeout=5.0)
    headers = {"Authorization": "Bearer super_secret_token_123"}

    with TestClient(app) as client:
        outcome: dict[str, dict] = {}

        def background_launch():
            outcome["result"] = open_application("demo_remote_app")

        t = threading.Thread(target=background_launch)
        t.start()

        pending_id = None
        for _ in range(30):
            pending_res = client.get("/api/approvals", headers=headers).json()["pending"]
            if pending_res:
                pending_id = pending_res[0]["id"]
                assert pending_res[0]["app"] == "demo_remote_app"
                break
            time.sleep(0.05)

        assert pending_id is not None
        decision_res = client.post(
            f"/api/approvals/{pending_id}",
            json={"approved": True},
            headers=headers,
        )
        assert decision_res.status_code == 200
        t.join(timeout=2.0)
        assert outcome["result"]["status"] == "launched"
