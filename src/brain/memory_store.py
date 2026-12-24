from contextlib import closing
from datetime import datetime
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import unicodedata
import uuid
from typing import Any

from src.utils.logger import get_logger

logger = get_logger("jarvis.memory")

DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "data" / "jarvis_memory.db"
DEFAULT_STALE_SECONDS = 6 * 3600
MIN_SUMMARY_MESSAGES = 4
MIN_SUMMARY_CHARS = 180
MIN_SUMMARY_USER_CHARS = 25

_PT_STOPWORDS = {
    "de", "do", "da", "dos", "das", "em", "no", "na", "nos", "nas",
    "um", "uma", "uns", "umas", "para", "por", "com", "sem", "que",
    "como", "sobre", "isso", "esse", "essa", "aquele", "aquela",
    "meu", "minha", "meus", "minhas", "seu", "sua", "ao", "aos",
}


def _normalize_key(raw_key: str) -> str:
    """Converte uma chave textual em identificador seguro sem acentos."""
    ascii_text = (
        unicodedata.normalize("NFKD", raw_key.strip().lower())
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    return re.sub(r"[^a-z0-9_]+", "_", ascii_text).strip("_")


def _extract_search_tokens(raw_query: str) -> list[str]:
    """Extrai termos úteis para busca FTS5/LIKE sem risco de erro de sintaxe."""
    tokens = re.findall(r"[\w]+", raw_query.lower(), flags=re.UNICODE)
    filtered = [
        tok
        for tok in tokens
        if (len(tok) >= 2 or tok.isdigit()) and tok not in _PT_STOPWORDS
    ]
    seen: set[str] = set()
    unique: list[str] = []
    for tok in filtered:
        if tok not in seen:
            seen.add(tok)
            unique.append(tok)
        if len(unique) >= 8:
            break
    return unique


def _build_fts_query(raw_query: str) -> str:
    tokens = _extract_search_tokens(raw_query)
    if not tokens:
        return ""
    return " OR ".join(f'"{tok}"*' for tok in tokens)


def _format_local_date(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).strftime("%d/%m/%Y %H:%M")


class MemoryStore:
    """Persistência leve em SQLite + FTS5: sessão ativa, fatos fixos e páginas de resumo."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        env_path = os.getenv("JARVIS_MEMORY_DB", "").strip()
        resolved = Path(db_path) if db_path is not None else (Path(env_path) if env_path else DEFAULT_DB_PATH)
        self.db_path = resolved
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._fts_enabled = False
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    started_at REAL NOT NULL,
                    last_activity_at REAL NOT NULL,
                    ended_at REAL,
                    status TEXT NOT NULL DEFAULT 'active',
                    message_count INTEGER NOT NULL DEFAULT 0,
                    char_count INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    provider TEXT,
                    created_at REAL NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_messages_session_id
                    ON messages(session_id, id);

                CREATE TABLE IF NOT EXISTS facts (
                    key TEXT PRIMARY KEY,
                    category TEXT NOT NULL DEFAULT 'general',
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS session_summaries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT UNIQUE NOT NULL,
                    started_at REAL NOT NULL,
                    ended_at REAL NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    message_count INTEGER NOT NULL
                );
                """
            )

            for tokenizer in ("unicode61 remove_diacritics 2", "unicode61"):
                try:
                    conn.execute(
                        f"""
                        CREATE VIRTUAL TABLE IF NOT EXISTS summaries_fts USING fts5(
                            summary_id UNINDEXED,
                            title,
                            summary,
                            tokenize='{tokenizer}'
                        )
                        """
                    )
                    conn.execute(
                        f"""
                        CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(
                            fact_key UNINDEXED,
                            category,
                            content,
                            tokenize='{tokenizer}'
                        )
                        """
                    )
                    self._fts_enabled = True
                    break
                except sqlite3.OperationalError:
                    continue

            conn.commit()
            if not self._fts_enabled:
                logger.warning("FTS5 indisponível neste SQLite; usando fallback LIKE.")

    # --- Sessões e continuidade de chat ---

    def create_session(self, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        session_id = uuid.uuid4().hex[:12]
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO sessions (id, started_at, last_activity_at, status, message_count, char_count)
                VALUES (?, ?, ?, 'active', 0, 0)
                """,
                (session_id, ts, ts),
            )
            conn.commit()
        return {
            "id": session_id,
            "started_at": ts,
            "last_activity_at": ts,
            "ended_at": None,
            "status": "active",
            "message_count": 0,
            "char_count": 0,
        }

    def get_latest_active_session(self) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT id, started_at, last_activity_at, ended_at, status, message_count, char_count
                FROM sessions
                WHERE status = 'active'
                ORDER BY last_activity_at DESC
                LIMIT 1
                """
            ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def is_session_stale(
        session: dict[str, Any],
        stale_after_seconds: float = DEFAULT_STALE_SECONDS,
        now: float | None = None,
    ) -> bool:
        current = time.time() if now is None else now
        return (current - float(session["last_activity_at"])) >= stale_after_seconds

    def append_message(
        self,
        session_id: str,
        role: str,
        content: str,
        provider: str | None = None,
        now: float | None = None,
    ) -> int:
        if role not in {"user", "assistant"}:
            raise ValueError(f"Role inválido: {role}")
        clean_content = content.strip()
        if not clean_content:
            raise ValueError("Conteúdo da mensagem não pode ser vazio.")
        ts = time.time() if now is None else now
        length = len(clean_content)

        with self._lock, closing(self._connect()) as conn:
            cur = conn.execute(
                """
                INSERT INTO messages (session_id, role, content, provider, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (session_id, role, clean_content, provider, ts),
            )
            conn.execute(
                """
                UPDATE sessions
                SET last_activity_at = ?,
                    message_count = message_count + 1,
                    char_count = char_count + ?
                WHERE id = ?
                """,
                (ts, length, session_id),
            )
            conn.commit()
            return int(cur.lastrowid)

    def get_recent_messages(self, session_id: str, limit: int = 8) -> list[dict[str, Any]]:
        safe_limit = max(1, int(limit))
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT role, content, provider, created_at
                FROM messages
                WHERE session_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (session_id, safe_limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def get_session_stats(self, session_id: str) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT
                    s.id,
                    s.started_at,
                    s.last_activity_at,
                    s.status,
                    s.message_count,
                    s.char_count,
                    COALESCE(SUM(CASE WHEN m.role = 'user' THEN LENGTH(m.content) ELSE 0 END), 0) AS user_chars
                FROM sessions s
                LEFT JOIN messages m ON m.session_id = s.id
                WHERE s.id = ?
                GROUP BY s.id
                """,
                (session_id,),
            ).fetchone()
        return dict(row) if row else None

    def is_session_worth_summarizing(
        self,
        session_id: str,
        min_messages: int = MIN_SUMMARY_MESSAGES,
        min_chars: int = MIN_SUMMARY_CHARS,
        min_user_chars: int = MIN_SUMMARY_USER_CHARS,
    ) -> bool:
        stats = self.get_session_stats(session_id)
        if not stats:
            return False
        return (
            int(stats["message_count"]) >= min_messages
            and int(stats["char_count"]) >= min_chars
            and int(stats["user_chars"]) >= min_user_chars
        )

    def get_session_transcript(self, session_id: str, max_chars: int = 10000) -> str:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT role, content
                FROM messages
                WHERE session_id = ?
                ORDER BY id ASC
                """,
                (session_id,),
            ).fetchall()
        lines = [
            f"{'Usuário' if r['role'] == 'user' else 'Jarvis'}: {r['content']}"
            for r in rows
        ]
        transcript = "\n".join(lines)
        if len(transcript) <= max_chars:
            return transcript
        # Preserva início e fim para manter objetivo original + desfecho
        half = max_chars // 2
        return f"{transcript[:half]}\n[...trecho omitido...]\n{transcript[-half:]}"

    def discard_session(self, session_id: str, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                "UPDATE sessions SET status = 'discarded', ended_at = ? WHERE id = ?",
                (ts, session_id),
            )
            conn.commit()

    # --- Páginas de resumo (episódicas) ---

    def save_session_summary(
        self,
        session_id: str,
        title: str,
        summary: str,
        ended_at: float | None = None,
    ) -> dict[str, Any]:
        clean_title = title.strip()[:120]
        clean_summary = summary.strip()[:1500]
        if not clean_title or not clean_summary:
            raise ValueError("Título e resumo não podem ser vazios.")
        ts = time.time() if ended_at is None else ended_at

        with self._lock, closing(self._connect()) as conn:
            session = conn.execute(
                "SELECT started_at, message_count FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if not session:
                raise ValueError(f"Sessão '{session_id}' não encontrada.")

            conn.execute(
                """
                INSERT INTO session_summaries (session_id, started_at, ended_at, title, summary, message_count)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    ended_at = excluded.ended_at,
                    title = excluded.title,
                    summary = excluded.summary,
                    message_count = excluded.message_count
                """,
                (session_id, session["started_at"], ts, clean_title, clean_summary, session["message_count"]),
            )
            row = conn.execute(
                "SELECT id, session_id, started_at, ended_at, title, summary, message_count FROM session_summaries WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            summary_id = int(row["id"])

            if self._fts_enabled:
                conn.execute("DELETE FROM summaries_fts WHERE summary_id = ?", (summary_id,))
                conn.execute(
                    "INSERT INTO summaries_fts (summary_id, title, summary) VALUES (?, ?, ?)",
                    (summary_id, clean_title, clean_summary),
                )

            conn.execute(
                "UPDATE sessions SET status = 'archived', ended_at = ? WHERE id = ?",
                (ts, session_id),
            )
            conn.commit()
            return dict(row)

    def get_latest_summary(self) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT id, session_id, started_at, ended_at, title, summary, message_count
                FROM session_summaries
                ORDER BY ended_at DESC, id DESC
                LIMIT 1
                """
            ).fetchone()
        return dict(row) if row else None

    def list_summaries(self, limit: int = 20) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 100))
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT id, session_id, started_at, ended_at, title, summary, message_count
                FROM session_summaries
                ORDER BY ended_at DESC, id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_summary(self, summary_id: int) -> bool:
        with self._lock, closing(self._connect()) as conn:
            cur = conn.execute("DELETE FROM session_summaries WHERE id = ?", (int(summary_id),))
            deleted = cur.rowcount > 0
            if deleted and self._fts_enabled:
                conn.execute("DELETE FROM summaries_fts WHERE summary_id = ?", (int(summary_id),))
            conn.commit()
        return deleted

    # --- Post-its fixos (fatos e preferências) ---

    def set_fact(
        self,
        key: str,
        content: str,
        category: str = "general",
        now: float | None = None,
    ) -> dict[str, Any]:
        norm_key = _normalize_key(key)
        clean_content = content.strip()[:600]
        clean_category = _normalize_key(category) or "general"
        if not norm_key or not clean_content:
            raise ValueError("Chave e conteúdo do fato são obrigatórios.")
        ts = time.time() if now is None else now

        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO facts (key, category, content, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    category = excluded.category,
                    content = excluded.content,
                    updated_at = excluded.updated_at
                """,
                (norm_key, clean_category, clean_content, ts, ts),
            )
            if self._fts_enabled:
                conn.execute("DELETE FROM facts_fts WHERE fact_key = ?", (norm_key,))
                conn.execute(
                    "INSERT INTO facts_fts (fact_key, category, content) VALUES (?, ?, ?)",
                    (norm_key, clean_category, clean_content),
                )
            row = conn.execute(
                "SELECT key, category, content, created_at, updated_at FROM facts WHERE key = ?",
                (norm_key,),
            ).fetchone()
            conn.commit()
            return dict(row)

    def delete_fact(self, key: str) -> bool:
        norm_key = _normalize_key(key)
        if not norm_key:
            return False
        with self._lock, closing(self._connect()) as conn:
            cur = conn.execute("DELETE FROM facts WHERE key = ?", (norm_key,))
            deleted = cur.rowcount > 0
            if deleted and self._fts_enabled:
                conn.execute("DELETE FROM facts_fts WHERE fact_key = ?", (norm_key,))
            conn.commit()
        return deleted

    def list_facts(self, limit: int = 30) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 200))
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT key, category, content, created_at, updated_at
                FROM facts
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    # --- Busca e injeção enxuta de contexto ---

    def search_memory(self, query: str, limit: int = 5) -> dict[str, Any]:
        safe_limit = max(1, min(int(limit), 10))
        clean_q = (query or "").strip()

        if not clean_q:
            return {
                "query": "",
                "facts": self.list_facts(limit=safe_limit),
                "summaries": self.list_summaries(limit=safe_limit),
            }

        fts_q = _build_fts_query(clean_q)
        tokens = _extract_search_tokens(clean_q)

        facts_rows: list[sqlite3.Row] = []
        summaries_rows: list[sqlite3.Row] = []

        with self._lock, closing(self._connect()) as conn:
            used_fts = False
            if self._fts_enabled and fts_q:
                try:
                    facts_rows = conn.execute(
                        """
                        SELECT f.key, f.category, f.content, f.updated_at
                        FROM facts_fts fts
                        JOIN facts f ON f.key = fts.fact_key
                        WHERE facts_fts MATCH ?
                        ORDER BY bm25(facts_fts)
                        LIMIT ?
                        """,
                        (fts_q, safe_limit),
                    ).fetchall()
                    summaries_rows = conn.execute(
                        """
                        SELECT s.id, s.ended_at, s.title, s.summary, s.message_count
                        FROM summaries_fts fts
                        JOIN session_summaries s ON s.id = fts.summary_id
                        WHERE summaries_fts MATCH ?
                        ORDER BY bm25(summaries_fts)
                        LIMIT ?
                        """,
                        (fts_q, safe_limit),
                    ).fetchall()
                    used_fts = True
                except sqlite3.OperationalError:
                    used_fts = False

            if not used_fts:
                like_terms = tokens if tokens else [clean_q.lower()]
                fact_clause = " OR ".join(
                    "(LOWER(key) LIKE ? OR LOWER(category) LIKE ? OR LOWER(content) LIKE ?)"
                    for _ in like_terms
                )
                fact_params: list[Any] = []
                for term in like_terms:
                    pat = f"%{term}%"
                    fact_params.extend([pat, pat, pat])
                fact_params.append(safe_limit)
                facts_rows = conn.execute(
                    f"""
                    SELECT key, category, content, updated_at
                    FROM facts
                    WHERE {fact_clause}
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    fact_params,
                ).fetchall()

                sum_clause = " OR ".join(
                    "(LOWER(title) LIKE ? OR LOWER(summary) LIKE ?)"
                    for _ in like_terms
                )
                sum_params: list[Any] = []
                for term in like_terms:
                    pat = f"%{term}%"
                    sum_params.extend([pat, pat])
                sum_params.append(safe_limit)
                summaries_rows = conn.execute(
                    f"""
                    SELECT id, ended_at, title, summary, message_count
                    FROM session_summaries
                    WHERE {sum_clause}
                    ORDER BY ended_at DESC
                    LIMIT ?
                    """,
                    sum_params,
                ).fetchall()

        return {
            "query": clean_q,
            "facts": [dict(r) for r in facts_rows],
            "summaries": [
                {
                    "id": int(r["id"]),
                    "date": _format_local_date(float(r["ended_at"])),
                    "title": r["title"],
                    "summary": r["summary"],
                    "message_count": int(r["message_count"]),
                }
                for r in summaries_rows
            ],
        }

    def build_memory_context(self, max_facts: int = 20, max_chars: int = 1800) -> str:
        """Monta bloco curto com post-its + apenas a última página do diário."""
        facts = self.list_facts(limit=max_facts)
        latest = self.get_latest_summary()
        if not facts and not latest:
            return ""

        parts: list[str] = ["[MEMÓRIA PERSISTENTE]"]
        if facts:
            parts.append("Fatos e preferências salvos:")
            for fact in facts:
                parts.append(f"- [{fact['category']}] {fact['key']}: {fact['content']}")

        if latest:
            date_str = _format_local_date(float(latest["ended_at"]))
            parts.append(f"Última sessão registrada ({date_str} — {latest['title']}):")
            parts.append(latest["summary"])

        parts.append(
            "Para assuntos de sessões mais antigas, use search_memory. "
            "Para guardar ou apagar fatos fixos quando solicitado, use remember_fact ou forget_fact."
        )
        block = "\n".join(parts).strip()
        if len(block) > max_chars:
            return block[: max_chars - 3].rstrip() + "..."
        return block
