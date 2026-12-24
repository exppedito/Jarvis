import pytest

from src.tools.memory_tools import set_memory_store


@pytest.fixture(autouse=True)
def _isolate_memory_db(monkeypatch, tmp_path):
    """Impede que testes leiam ou gravem no banco real data/jarvis_memory.db."""
    monkeypatch.setenv("JARVIS_MEMORY_DB", str(tmp_path / "test_jarvis_memory.db"))
    set_memory_store(None)
    yield
    set_memory_store(None)
