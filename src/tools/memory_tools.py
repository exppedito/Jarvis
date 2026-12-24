from src.brain.memory_store import MemoryStore

_active_store: MemoryStore | None = None


def set_memory_store(store: MemoryStore | None) -> None:
    """Define a instância ativa de MemoryStore utilizada pelas ferramentas do LLM."""
    global _active_store
    _active_store = store


def get_memory_store() -> MemoryStore:
    """Retorna a instância ativa de MemoryStore (ou inicializa o banco padrão)."""
    global _active_store
    if _active_store is None:
        _active_store = MemoryStore()
    return _active_store


def remember_fact(key: str, content: str, category: str = "general") -> dict:
    """Salva ou atualiza um fato ou preferência permanente na memória do assistente.

    Args:
        key: Identificador curto e descritivo do fato (ex: pc_ram, preferencia_respostas).
        content: Informação concisa a ser lembrada entre sessões.
        category: Categoria opcional do fato (ex: hardware, preferencia, projeto, rotina).
    """
    try:
        saved = get_memory_store().set_fact(key=key, content=content, category=category)
        return {"status": "ok", "fact": saved}
    except Exception as e:
        return {"status": "error", "details": str(e)}


def forget_fact(key: str) -> dict:
    """Remove um fato permanente da memória do assistente pela sua chave.

    Args:
        key: Identificador do fato que deve ser apagado.
    """
    try:
        deleted = get_memory_store().delete_fact(key=key)
        if not deleted:
            return {"status": "not_found", "details": f"Nenhum fato encontrado para a chave '{key}'."}
        return {"status": "ok", "deleted_key": key}
    except Exception as e:
        return {"status": "error", "details": str(e)}


def search_memory(query: str, limit: int = 5) -> dict:
    """Busca fatos salvos e páginas de resumos de sessões anteriores na memória persistente.

    Args:
        query: Palavras-chave do assunto pesquisado; vazio lista os registros mais recentes.
        limit: Quantidade máxima de resultados por tipo (entre 1 e 10).
    """
    try:
        safe_limit = max(1, min(int(limit), 10))
        results = get_memory_store().search_memory(query=query, limit=safe_limit)
        return {"status": "ok", **results}
    except Exception as e:
        return {"status": "error", "details": str(e)}
