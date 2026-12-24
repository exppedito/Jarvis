from pathlib import Path

from src.brain.memory_store import MemoryStore
from src.tools.memory_tools import forget_fact, remember_fact, search_memory, set_memory_store


def test_session_continuity_persists_across_instances(tmp_path: Path):
    db_file = tmp_path / "memory.db"
    store1 = MemoryStore(db_file)
    session = store1.create_session(now=1000.0)
    store1.append_message(session["id"], "user", "Analisa esse código VBA", provider="groq", now=1001.0)
    store1.append_message(session["id"], "assistant", "Código bem modularizado.", provider="groq", now=1002.0)

    # Simula reinício completo do servidor abrindo uma nova instância
    store2 = MemoryStore(db_file)
    active = store2.get_latest_active_session()
    assert active is not None
    assert active["id"] == session["id"]
    msgs = store2.get_recent_messages(session["id"], limit=8)
    assert len(msgs) == 2
    assert msgs[0]["content"] == "Analisa esse código VBA"
    assert msgs[1]["role"] == "assistant"


def test_anti_fluff_filter_blocks_short_hi_session(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory.db")
    session = store.create_session(now=1000.0)
    store.append_message(session["id"], "user", "oi", now=1001.0)
    store.append_message(session["id"], "assistant", "Olá, senhor!", now=1002.0)

    assert store.is_session_worth_summarizing(session["id"]) is False
    store.discard_session(session["id"], now=1005.0)
    assert store.list_summaries() == []
    assert store.get_latest_active_session() is None


def test_separate_summary_pages_search_and_delete(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory.db")

    s1 = store.create_session(now=1000.0)
    store.append_message(s1["id"], "user", "Estou com erro 422 no PWA enviando código VBA grande.", now=1001.0)
    store.append_message(s1["id"], "assistant", "O limite max_length estava em 4000 caracteres.", now=1002.0)
    store.append_message(s1["id"], "user", "Pode subir para 25000 e ajustar o tratamento do erro?", now=1003.0)
    store.append_message(s1["id"], "assistant", "Feito! Agora scripts longos passam com resposta em 1.6s.", now=1004.0)
    assert store.is_session_worth_summarizing(s1["id"]) is True
    p1 = store.save_session_summary(
        s1["id"],
        "Erro 422 no PWA com VBA",
        "Aumentamos o limite para 25000 caracteres e otimizamos a memória de resposta.",
        ended_at=1010.0,
    )

    s2 = store.create_session(now=2000.0)
    store.append_message(s2["id"], "user", "Quero desenhar a memória persistente com SQLite.", now=2001.0)
    store.append_message(s2["id"], "assistant", "Podemos usar páginas separadas com FTS5.", now=2002.0)
    store.append_message(s2["id"], "user", "Ótimo, sem juntar tudo num único documento.", now=2003.0)
    store.append_message(s2["id"], "assistant", "Combinado, criaremos a tabela session_summaries.", now=2004.0)
    p2 = store.save_session_summary(
        s2["id"],
        "Arquitetura da memória",
        "Definimos páginas separadas em SQLite para evitar estouro de tokens.",
        ended_at=2010.0,
    )

    assert p1["id"] != p2["id"]
    assert len(store.list_summaries()) == 2
    assert store.get_latest_summary()["id"] == p2["id"]

    # Busca por assunto antigo (incluindo sem acento)
    found = store.search_memory("memoria erro 422")
    assert any(item["id"] == p1["id"] for item in found["summaries"])

    # Arranca apenas a página 1
    assert store.delete_summary(p1["id"]) is True
    assert len(store.list_summaries()) == 1
    assert store.get_latest_summary()["id"] == p2["id"]


def test_facts_crud_and_accent_normalization(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory.db")
    created = store.set_fact("Preferência Resposta", "Respostas curtas e diretas", category="Preferência", now=100.0)
    assert created["key"] == "preferencia_resposta"
    assert created["category"] == "preferencia"

    updated = store.set_fact("preferencia_resposta", "Respostas diretas com código pronto", category="preferencia", now=200.0)
    assert updated["created_at"] == 100.0
    assert updated["updated_at"] == 200.0

    found = store.search_memory("preferência código")
    assert len(found["facts"]) == 1
    assert found["facts"][0]["key"] == "preferencia_resposta"

    assert store.delete_fact("Preferência Resposta") is True
    assert store.list_facts() == []


def test_search_handles_special_chars_safely(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory.db")
    store.set_fact("stack", "Windows 11 + Git Bash + Python 3")
    res1 = store.search_memory("C++ On Error: (422) 'SELECT * FROM'")
    res2 = store.search_memory("   ")
    assert "facts" in res1 and "summaries" in res1
    assert len(res2["facts"]) == 1


def test_build_memory_context_injects_only_latest_page(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory.db")
    store.set_fact("pc_ram", "8 GB DDR4")

    s1 = store.create_session(now=100.0)
    store.save_session_summary(s1["id"], "Página Antiga", "Assunto antigo XYZ", ended_at=110.0)
    s2 = store.create_session(now=200.0)
    store.save_session_summary(s2["id"], "Página Recente", "Assunto recente ABC", ended_at=210.0)

    ctx = store.build_memory_context(max_chars=1800)
    assert "pc_ram: 8 GB DDR4" in ctx
    assert "Assunto recente ABC" in ctx
    assert "Assunto antigo XYZ" not in ctx


def test_memory_tools_roundtrip(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory.db")
    set_memory_store(store)
    try:
        res_save = remember_fact("gpu", "Radeon RX 580", category="hardware")
        assert res_save["status"] == "ok"

        res_search = search_memory("RX 580", limit=3)
        assert res_search["status"] == "ok"
        assert len(res_search["facts"]) == 1

        res_del = forget_fact("gpu")
        assert res_del["status"] == "ok"
        assert forget_fact("gpu")["status"] == "not_found"
    finally:
        set_memory_store(None)
