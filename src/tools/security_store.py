import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from src.utils.logger import get_logger

logger = get_logger("jarvis.tools.security_store")

DEFAULT_TTL_MINUTES = 30
MIN_TTL_MINUTES = 1
MAX_TTL_MINUTES = 1440


def _parse_iso_utc(value: str) -> datetime:
    """Converte string ISO-8601 para datetime UTC aware."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


@dataclass(frozen=True)
class ApprovalRecord:
    """Representa uma autorização temporária armazenada no banco local."""

    app_name: str
    resolved_path: str
    granted_at: str
    expires_at: str

    def remaining_minutes(self, now: datetime | None = None) -> int:
        ref = now or datetime.now(timezone.utc)
        expires_dt = _parse_iso_utc(self.expires_at)
        seconds = max(0.0, (expires_dt - ref).total_seconds())
        return max(1, int((seconds + 59) // 60)) if seconds > 0 else 0


@dataclass(frozen=True)
class ApprovalCheckResult:
    """Resultado determinístico da consulta de permissão temporária."""

    state: str  # active | expired | not_found | path_mismatch
    record: ApprovalRecord | None = None


def get_default_db_path() -> Path:
    """Retorna o caminho padrão (ou configurado via SECURITY_DB_PATH) do banco SQLite."""
    env_path = os.getenv("SECURITY_DB_PATH", "").strip()
    if env_path:
        return Path(env_path)
    root_dir = Path(__file__).resolve().parents[2]
    return root_dir / "data" / "jarvis_security.db"


def get_approval_ttl_minutes() -> int:
    """Lê o TTL configurável via TIMED_APPROVAL_TTL_MINUTES dentro dos limites seguros."""
    raw = os.getenv("TIMED_APPROVAL_TTL_MINUTES", str(DEFAULT_TTL_MINUTES)).strip()
    try:
        parsed = int(raw)
    except ValueError:
        logger.warning("Valor inválido em TIMED_APPROVAL_TTL_MINUTES ('%s'); usando padrão %d min.", raw, DEFAULT_TTL_MINUTES)
        return DEFAULT_TTL_MINUTES

    return max(MIN_TTL_MINUTES, min(MAX_TTL_MINUTES, parsed))


class SecurityStore:
    """Persistência leve em SQLite para autorizações temporárias (Timed Approval)."""

    def __init__(self, db_path: Path | str | None = None):
        self.db_path = Path(db_path) if db_path is not None else get_default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS timed_approvals (
                    app_name TEXT PRIMARY KEY,
                    resolved_path TEXT NOT NULL,
                    granted_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def check_approval(
        self,
        app_name: str,
        resolved_path: str,
        now: datetime | None = None,
    ) -> ApprovalCheckResult:
        """Verifica se existe autorização ativa e compatível com o executável resolvido."""
        ref_now = now or datetime.now(timezone.utc)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT app_name, resolved_path, granted_at, expires_at
                FROM timed_approvals
                WHERE app_name = ?
                """,
                (app_name,),
            ).fetchone()

        if row is None:
            return ApprovalCheckResult(state="not_found")

        record = ApprovalRecord(
            app_name=row[0],
            resolved_path=row[1],
            granted_at=row[2],
            expires_at=row[3],
        )

        if record.resolved_path.startswith("uwp:") or resolved_path.startswith("uwp:"):
            same_target = record.resolved_path.lower() == resolved_path.lower()
        else:
            same_target = os.path.normcase(os.path.normpath(record.resolved_path)) == os.path.normcase(
                os.path.normpath(resolved_path)
            )

        if not same_target:
            return ApprovalCheckResult(state="path_mismatch", record=record)

        expires_dt = _parse_iso_utc(record.expires_at)
        if expires_dt <= ref_now:
            return ApprovalCheckResult(state="expired", record=record)

        return ApprovalCheckResult(state="active", record=record)

    def grant_approval(
        self,
        app_name: str,
        resolved_path: str,
        ttl_minutes: int | None = None,
        now: datetime | None = None,
    ) -> ApprovalRecord:
        """Persiste ou renova uma autorização temporária após confirmação explícita do usuário."""
        ref_now = now or datetime.now(timezone.utc)
        effective_ttl = (
            max(MIN_TTL_MINUTES, min(MAX_TTL_MINUTES, int(ttl_minutes)))
            if ttl_minutes is not None
            else get_approval_ttl_minutes()
        )
        expires_dt = ref_now + timedelta(minutes=effective_ttl)
        granted_iso = ref_now.isoformat()
        expires_iso = expires_dt.isoformat()

        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO timed_approvals (app_name, resolved_path, granted_at, expires_at)
                VALUES (?, ?, ?, ?)
                """,
                (app_name, resolved_path, granted_iso, expires_iso),
            )
            conn.commit()

        logger.info(
            "Permissão temporária gravada: app=%s, ttl=%dmin, expires_at=%s",
            app_name,
            effective_ttl,
            expires_iso,
        )
        return ApprovalRecord(
            app_name=app_name,
            resolved_path=resolved_path,
            granted_at=granted_iso,
            expires_at=expires_iso,
        )

    def revoke_approval(self, app_name: str) -> bool:
        """Remove explicitamente uma permissão temporária armazenada."""
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM timed_approvals WHERE app_name = ?",
                (app_name,),
            )
            conn.commit()
            removed = cursor.rowcount > 0

        if removed:
            logger.info("Permissão temporária revogada para '%s'.", app_name)
        return removed

    def list_active_approvals(self, now: datetime | None = None) -> list[dict]:
        """Lista todas as permissões temporárias atualmente válidas (não expiradas)."""
        ref_now = now or datetime.now(timezone.utc)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT app_name, resolved_path, granted_at, expires_at
                FROM timed_approvals
                ORDER BY expires_at ASC
                """
            ).fetchall()

        active: list[dict] = []
        for row in rows:
            record = ApprovalRecord(
                app_name=row[0],
                resolved_path=row[1],
                granted_at=row[2],
                expires_at=row[3],
            )
            expires_dt = _parse_iso_utc(record.expires_at)
            if expires_dt > ref_now:
                active.append(
                    {
                        "app_name": record.app_name,
                        "resolved_path": record.resolved_path,
                        "granted_at": record.granted_at,
                        "expires_at": record.expires_at,
                        "remaining_minutes": record.remaining_minutes(ref_now),
                    }
                )
        return active
