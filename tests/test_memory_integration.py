from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from src.api.server import create_app
from src.brain import llm_client
from src.brain.llm_client import JarvisBrain
from src.brain.memory_store import MemoryStore


def _make_brain(monkeypatch, db_path: Path, provider="groq", stale_seconds=3600.0):
    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.setenv("GEMINI_API_KEY", "AIza_test_key")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash-lite")
    monkeypatch.setenv("GROQ_MODEL", "llama-3.3-70b-versatile")

    fake_gemini = MagicMock()
    fake_groq = MagicMock()
    monkeypatch.setattr(llm_client.genai, "Client", lambda api_key: fake_gemini)
    monkeypatch.setattr(llm_client, "Groq", lambda api_key: fake_groq)

    store = MemoryStore(db_path)
    brain = JarvisBrain(memory_store=store, session_stale_seconds=stale_seconds)
    return brain, store, fake_gemini, fake_groq


def test_brain_restores_chat_after_restart(monkeypatch, tmp_path: Path):
    db_file = tmp_path / "memory.db"
    brain1, _, _, fake_groq1 = _make_brain(monkeypatch, db_file)
    fake_groq1.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="Anotado, senhor.", tool_calls=None))]
    )
    assert brain1.think("Meu PC tem 8 GB de RAM.") == "Anotado, senhor."
    brain1.close()

    # Simula novo processo subindo após queda/reinício
    brain2, _, _, _ = _make_brain(monkeypatch, db_file)
    assert brain2.session_id == brain1.session_id
    assert len(brain2.groq_history) == 3  # system + user + assistant
    assert brain2.groq_history[1]["content"] == "Meu PC tem 8 GB de RAM."
    assert len(brain2.gemini_history) == 2
    assert brain2.gemini_history[1].role == "model"


def test_failover_syncs_previous_groq_turns_to_gemini(monkeypatch, tmp_path: Path):
    db_file = tmp_path / "memory.db"
    brain, _, fake_gemini, fake_groq = _make_brain(monkeypatch, db_file, provider="groq")

    fake_groq.chat.completions.create.side_effect = [
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Entendi sobre o VBA.", tool_calls=None))]),
        RuntimeError("429 RESOURCE_EXHAUSTED"),
    ]
    fake_gemini.models.generate_content.return_value = SimpleNamespace(
        text="Continuando a análise do VBA pelo Gemini.",
        function_calls=None,
    )

    assert brain.think("Revisa meu script VBA") == "Entendi sobre o VBA."
    assert brain.think("E como melhorar?") == "Continuando a análise do VBA pelo Gemini."
    assert brain.last_provider == "gemini"
    # Gemini recebeu o turno 1 vindo do Groq via SQLite
    assert any(
        item.parts and getattr(item.parts[0], "text", "") == "Revisa meu script VBA"
        for item in brain.gemini_history
    )


def test_reset_memory_discards_short_chat_and_archives_rich_chat(monkeypatch, tmp_path: Path):
    db_file = tmp_path / "memory.db"
    brain, store, _, fake_groq = _make_brain(monkeypatch, db_file, provider="groq")
    store.set_fact("pc_gpu", "RX 580", category="hardware")

    # Sessão trivial: "oi" -> não deve virar página nem chamar API de resumo
    fake_groq.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="Olá, senhor.", tool_calls=None))]
    )
    brain.think("oi")
    res_short = brain.reset_memory()
    assert res_short["archived"] is False
    assert store.list_summaries() == []
    assert store.list_facts()[0]["key"] == "pc_gpu"

    # Sessão relevante: 4 mensagens + >=180 chars -> cria página separada
    fake_groq.chat.completions.create.side_effect = [
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="O erro 422 ocorreu por causa do limite max_length=4000 no Pydantic do server.py.", tool_calls=None))]),
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Subimos para 25000 caracteres e o PWA aceitou o script completo em 1.6 segundos.", tool_calls=None))]),
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"title":"Fix erro 422 VBA","summary":"Subimos max_length para 25000 no server.py e validamos resposta em 1.6s."}', tool_calls=None))]),
    ]
    brain.think("Estou tomando erro 422 enviando um código VBA grande no PWA.")
    brain.think("Resolve isso e aumenta o limite para aceitar scripts inteiros.")
    res_rich = brain.reset_memory()

    assert res_rich["archived"] is True
    assert res_rich["summary"]["title"] == "Fix erro 422 VBA"
    assert len(store.list_summaries()) == 1
    assert "Fix erro 422 VBA" in brain.system_prompt
    assert "pc_gpu: RX 580" in brain.system_prompt


def test_memory_api_routes_auth_and_crud(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("JARVIS_API_TOKEN", "secret-test-token")
    store = MemoryStore(tmp_path / "api_memory.db")
    store.set_fact("editor", "VS Code", category="setup")
    s1 = store.create_session(now=100.0)
    page = store.save_session_summary(s1["id"], "Setup inicial", "Configuramos Git Bash e VS Code.", ended_at=120.0)

    fake_brain = MagicMock()
    fake_brain.provider = "groq"
    fake_brain.last_provider = "groq"
    fake_brain.gemini_model = "gemini-2.5-flash-lite"
    fake_brain.groq_model = "llama-3.3-70b-versatile"
    fake_brain.memory_store = store
    fake_brain.reset_memory.return_value = {"archived": False}

    app = create_app(brain=fake_brain)
    headers = {"Authorization": "Bearer secret-test-token"}

    with TestClient(app) as client:
        assert client.get("/api/memory").status_code == 401

        mem = client.get("/api/memory", headers=headers)
        assert mem.status_code == 200
        data = mem.json()
        assert len(data["facts"]) == 1
        assert len(data["summaries"]) == 1

        assert client.delete("/api/memory/facts/editor", headers=headers).status_code == 200
        assert client.delete("/api/memory/facts/editor", headers=headers).status_code == 404

        assert client.delete(f"/api/memory/summaries/{page['id']}", headers=headers).status_code == 200
        assert client.delete(f"/api/memory/summaries/{page['id']}", headers=headers).status_code == 404
