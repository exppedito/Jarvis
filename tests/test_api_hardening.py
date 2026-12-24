from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from src.api.server import create_app


def _make_fake_brain():
    brain = MagicMock()
    brain.provider = "groq"
    brain.last_provider = "groq"
    brain.gemini_model = "gemini-2.5-flash-lite"
    brain.groq_model = "llama-3.3-70b-versatile"
    brain.memory_store = None
    return brain


def test_openapi_disabled_and_security_headers_present(monkeypatch):
    monkeypatch.setenv("JARVIS_API_TOKEN", "a" * 40)
    app = create_app(brain=_make_fake_brain())
    headers = {"Authorization": f"Bearer {'a' * 40}"}

    with TestClient(app) as client:
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404

        index = client.get("/")
        assert index.status_code == 200
        assert index.headers["x-content-type-options"] == "nosniff"
        assert index.headers["x-frame-options"] == "DENY"
        assert index.headers["referrer-policy"] == "no-referrer"

        health = client.get("/api/health", headers=headers)
        assert health.status_code == 200
        assert health.headers["cache-control"] == "no-store"


def test_auth_rate_limiter_blocks_brute_force(monkeypatch):
    valid_token = "b" * 40
    monkeypatch.setenv("JARVIS_API_TOKEN", valid_token)
    app = create_app(brain=_make_fake_brain(), auth_max_failures=3, auth_lockout_seconds=60.0)
    bad_headers = {"Authorization": "Bearer wrong-token"}
    good_headers = {"Authorization": f"Bearer {valid_token}"}

    with TestClient(app) as client:
        assert client.get("/api/health", headers=bad_headers).status_code == 403
        assert client.get("/api/health", headers=bad_headers).status_code == 403

        locked = client.get("/api/health", headers=bad_headers)
        assert locked.status_code == 429
        assert "retry-after" in locked.headers

        # Mesmo o token válido fica bloqueado até o fim do lockout
        assert client.get("/api/health", headers=good_headers).status_code == 429


def test_auth_rate_limiter_resets_after_valid_token(monkeypatch):
    valid_token = "c" * 40
    monkeypatch.setenv("JARVIS_API_TOKEN", valid_token)
    app = create_app(brain=_make_fake_brain(), auth_max_failures=3, auth_lockout_seconds=60.0)
    bad_headers = {"Authorization": "Bearer wrong-token"}
    good_headers = {"Authorization": f"Bearer {valid_token}"}

    with TestClient(app) as client:
        assert client.get("/api/health", headers=bad_headers).status_code == 403
        assert client.get("/api/health", headers=bad_headers).status_code == 403
        assert client.get("/api/health", headers=good_headers).status_code == 200
        # Contador zerado após sucesso
        assert client.get("/api/health", headers=bad_headers).status_code == 403
        assert client.get("/api/health", headers=bad_headers).status_code == 403
