from types import SimpleNamespace
from unittest.mock import MagicMock
import pytest
from google.genai import types
from src.brain import llm_client
from src.brain.llm_client import JarvisBrain, MAX_HISTORY_MESSAGES, _is_configured_key


def _make_bare_brain(monkeypatch, provider="gemini", gemini_key="real-gemini-key", groq_key="real-groq-key"):
    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.setenv("GEMINI_API_KEY", gemini_key)
    monkeypatch.setenv("GROQ_API_KEY", groq_key)
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.8-flash")
    monkeypatch.delenv("GROQ_MODEL", raising=False)

    fake_gemini = MagicMock()
    fake_groq = MagicMock()
    fake_groq.models.list.return_value = SimpleNamespace(
        data=[
            SimpleNamespace(id="whisper-large-v3", active=True),
            SimpleNamespace(id="llama-3.3-70b-versatile", active=True),
        ]
    )

    monkeypatch.setattr(llm_client.genai, "Client", lambda api_key: fake_gemini)
    monkeypatch.setattr(llm_client, "Groq", lambda api_key: fake_groq)
    brain = JarvisBrain()
    return brain, fake_gemini, fake_groq


def test_is_configured_key_rejects_placeholders():
    assert not _is_configured_key("")
    assert not _is_configured_key("sua_chave_aqui")
    assert not _is_configured_key("sua_chave_opcional_aqui")
    assert not _is_configured_key("sua_chave_opcional_de_fallback_aqui")
    assert _is_configured_key("gsk_valid_token_123")


def test_init_rejects_placeholder_primary_key(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "sua_chave_aqui")
    monkeypatch.setenv("GROQ_API_KEY", "sua_chave_opcional_de_fallback_aqui")

    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        JarvisBrain()


def test_resolve_groq_model_filters_non_chat_models(monkeypatch):
    brain, _, _ = _make_bare_brain(monkeypatch, provider="groq", gemini_key="sua_chave_aqui")
    assert brain.groq_model == "llama-3.3-70b-versatile"


def test_trim_gemini_history_preserves_function_call_pairs(monkeypatch):
    brain, _, _ = _make_bare_brain(monkeypatch)
    # Preenche histórico de modo que o ponto de corte caia em um function_response
    history = []
    for i in range(6):
        history.append(types.Content(role="user", parts=[types.Part(text=f"pergunta {i}")]))
        history.append(types.Content(role="model", parts=[types.Part(text=f"resposta {i}")]))

    # Adiciona um par function_call / function_response no meio para testar corte seguro
    history.extend(
        [
            types.Content(role="user", parts=[types.Part(text="abra calculadora")]),
            types.Content(
                role="model",
                parts=[types.Part.from_function_call(name="open_application", args={"app_name": "calculadora"})],
            ),
            types.Content(
                role="user",
                parts=[types.Part.from_function_response(name="open_application", response={"status": "launched"})],
            ),
            types.Content(role="model", parts=[types.Part(text="Calculadora aberta.")]),
        ]
    )
    assert len(history) > MAX_HISTORY_MESSAGES
    brain.gemini_history = history
    brain._trim_gemini_history()

    assert len(brain.gemini_history) <= MAX_HISTORY_MESSAGES
    first = brain.gemini_history[0]
    assert first.role == "user"
    assert getattr(first.parts[0], "text", None) is not None


def test_trim_groq_history_preserves_system_and_tool_pairs(monkeypatch):
    brain, _, _ = _make_bare_brain(monkeypatch)
    history = [{"role": "system", "content": "sys"}]
    for i in range(8):
        history.append({"role": "user", "content": f"u{i}"})
        history.append({"role": "assistant", "content": f"a{i}"})
    history.extend(
        [
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "type": "function", "function": {"name": "x", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "1", "content": "{}"},
            {"role": "assistant", "content": "feito"},
        ]
    )
    brain.groq_history = history
    brain._trim_groq_history()

    assert brain.groq_history[0]["role"] == "system"
    assert brain.groq_history[1]["role"] == "user"


def test_call_with_retry_skips_sleep_on_per_day_quota(monkeypatch):
    brain, _, _ = _make_bare_brain(monkeypatch)
    sleeps = []
    monkeypatch.setattr(llm_client.time, "sleep", lambda sec: sleeps.append(sec))

    attempts = {"count": 0}

    def fail_per_day():
        attempts["count"] += 1
        raise RuntimeError("429 RESOURCE_EXHAUSTED PerDay limit")

    with pytest.raises(RuntimeError, match="PerDay"):
        brain._call_with_retry(fail_per_day, max_retries=3)

    assert attempts["count"] == 1
    assert sleeps == []


def test_call_with_retry_retries_transient_503_with_backoff(monkeypatch):
    brain, _, _ = _make_bare_brain(monkeypatch)
    sleeps = []
    monkeypatch.setattr(llm_client.time, "sleep", lambda sec: sleeps.append(sec))

    attempts = {"count": 0}

    def flaky():
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise RuntimeError("503 UNAVAILABLE")
        return "ok"

    assert brain._call_with_retry(flaky, max_retries=3) == "ok"
    assert attempts["count"] == 3
    assert sleeps == [1.5, 3.0]


def test_think_gemini_rolls_back_history_and_fails_over_to_groq_with_tool_call(monkeypatch):
    brain, fake_gemini, fake_groq = _make_bare_brain(monkeypatch)
    brain.gemini_history = [types.Content(role="user", parts=[types.Part(text="oi")])]
    checkpoint_len = len(brain.gemini_history)

    fake_gemini.models.generate_content.side_effect = RuntimeError("429 RESOURCE_EXHAUSTED PerDay")

    tool_call_msg = SimpleNamespace(
        content="",
        tool_calls=[
            SimpleNamespace(
                id="call_1",
                function=SimpleNamespace(name="list_allowed_applications", arguments="{}"),
            )
        ],
    )
    final_msg = SimpleNamespace(content="Os aplicativos liberados estão prontos, senhor.", tool_calls=None)
    fake_groq.chat.completions.create.side_effect = [
        SimpleNamespace(choices=[SimpleNamespace(message=tool_call_msg)]),
        SimpleNamespace(choices=[SimpleNamespace(message=final_msg)]),
    ]

    reply = brain.think("Quais apps você pode abrir?")
    assert "aplicativos" in reply.lower()
    # Histórico do Gemini não pode ter ficado corrompido após falha no turno
    assert len(brain.gemini_history) == checkpoint_len
    # Histórico do Groq deve terminar com a resposta final do assistente
    assert brain.groq_history[-1] == {"role": "assistant", "content": final_msg.content}


@pytest.mark.parametrize(
    ("exc_msg", "expected_snippet"),
    [
        ("429 PerDay", "limite diário"),
        ("429 RESOURCE_EXHAUSTED", "por minuto"),
        ("503 UNAVAILABLE", "sobrecarregados"),
        ("401 invalid_api_key", "autenticação"),
        ("404 NOT_FOUND", "não está disponível"),
        ("ConnectError: failed", "rede externa"),
        ("unexpected boom", "log do sistema"),
    ],
)
def test_format_clean_error_hides_raw_trace(exc_msg, expected_snippet):
    msg = JarvisBrain._format_clean_error(RuntimeError(exc_msg))
    assert expected_snippet in msg
    assert "*" not in msg and "`" not in msg


def test_call_with_retry_recovers_from_tool_use_failed(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_valid_test_key")
    monkeypatch.setenv("GROQ_MODEL", "llama-3.3-70b-versatile")
    monkeypatch.setattr("time.sleep", lambda _: None)

    from src.brain.llm_client import JarvisBrain

    brain = JarvisBrain()
    calls = {"count": 0}

    def flaky_tool_call():
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("Error code: 400 - {'error': {'code': 'tool_use_failed'}}")
        return "ok_recovered"

    result = brain._call_with_retry(flaky_tool_call)

    assert result == "ok_recovered"
    assert calls["count"] == 2


def test_gemini_per_day_cooldown_routes_directly_to_groq(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "AIza_valid_test_key")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_valid_test_key")
    monkeypatch.setenv("GROQ_MODEL", "llama-3.3-70b-versatile")

    from src.brain.llm_client import JarvisBrain

    brain = JarvisBrain()
    gemini_calls = {"count": 0}

    def fail_per_day(_user_input: str) -> str:
        gemini_calls["count"] += 1
        raise RuntimeError("429 RESOURCE_EXHAUSTED PerDay quota exceeded")

    monkeypatch.setattr(brain, "_think_gemini", fail_per_day)
    monkeypatch.setattr(brain, "_think_groq", lambda text: f"groq:{text}")

    first_reply = brain.think("turno 1")
    second_reply = brain.think("turno 2")

    assert first_reply == "groq:turno 1"
    assert second_reply == "groq:turno 2"
    assert gemini_calls["count"] == 1


def test_gemini_transient_503_cooldown_expires_and_recovers(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "AIza_valid_test_key")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_valid_test_key")
    monkeypatch.setenv("GROQ_MODEL", "llama-3.3-70b-versatile")

    from src.brain.llm_client import JarvisBrain

    brain = JarvisBrain()
    state = {"fail": True}

    def maybe_fail_gemini(text: str) -> str:
        if state["fail"]:
            raise RuntimeError("503 UNAVAILABLE overloaded")
        return f"gemini_ok:{text}"

    monkeypatch.setattr(brain, "_think_gemini", maybe_fail_gemini)
    monkeypatch.setattr(brain, "_think_groq", lambda text: f"groq_fallback:{text}")

    # 1º turno falha com 503 -> ativa cooldown de 30s e cai para Groq
    assert brain.think("oi") == "groq_fallback:oi"
    assert brain.gemini_cooldown_until > 0

    # Simula expiração do cooldown de 30s e volta a usar Gemini
    state["fail"] = False
    brain.gemini_cooldown_until = 0.0
    assert brain.think("voltou?") == "gemini_ok:voltou?"


def test_format_clean_error_handles_tool_use_failed():
    from src.brain.llm_client import JarvisBrain

    msg = JarvisBrain._format_clean_error(RuntimeError("Error code: 400 - tool_use_failed"))
    assert "formatar o comando" in msg
    assert "Traceback" not in msg
