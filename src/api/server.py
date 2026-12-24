import asyncio
import hmac
import os
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from src.brain.llm_client import JarvisBrain
from src.brain.memory_store import MemoryStore
from src.tools.app_launcher import set_approval_handler
from src.tools.memory_tools import get_memory_store, set_memory_store
from src.tools.monitor import get_jarvis_health, stop_background_monitor
from src.utils.logger import get_logger

logger = get_logger("jarvis.api")

STATIC_DIR = Path(__file__).resolve().parent / "static"
_BEARER_SCHEME = HTTPBearer(auto_error=False)


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=25000)


class ChatResponse(BaseModel):
    reply: str
    provider: str
    latency_ms: float


class ApprovalDecisionRequest(BaseModel):
    approved: bool


class RemoteApprovalManager:
    """Gerencia solicitações humanas de Timed Approval fora do controle do LLM para clientes remotos."""

    def __init__(self, timeout_seconds: float = 60.0) -> None:
        self.timeout_seconds = timeout_seconds
        self._lock = threading.Lock()
        self._pending: dict[str, dict[str, Any]] = {}

    def request_approval(self, request_info: dict[str, Any]) -> bool:
        request_id = uuid.uuid4().hex[:10]
        event = threading.Event()
        record = {
            "id": request_id,
            "app": request_info.get("app", ""),
            "resolved_path": request_info.get("resolved_path", ""),
            "ttl_minutes": request_info.get("ttl_minutes", 30),
            "status_reason": request_info.get("status_reason", "not_found"),
            "created_at": time.time(),
            "event": event,
            "approved": False,
        }

        with self._lock:
            self._pending[request_id] = record

        logger.info("Solicitação remota de aprovação criada (id=%s, app=%s)", request_id, record["app"])
        signaled = event.wait(timeout=self.timeout_seconds)

        with self._lock:
            finished = self._pending.pop(request_id, None)

        if not signaled or not finished:
            logger.warning("Solicitação remota de aprovação expirou sem resposta (id=%s)", request_id)
            return False

        return bool(finished["approved"])

    def list_pending(self) -> list[dict[str, Any]]:
        now = time.time()
        items: list[dict[str, Any]] = []
        with self._lock:
            for req_id, rec in self._pending.items():
                remaining = max(0, int(self.timeout_seconds - (now - rec["created_at"])))
                items.append(
                    {
                        "id": req_id,
                        "app": rec["app"],
                        "resolved_path": rec["resolved_path"],
                        "ttl_minutes": rec["ttl_minutes"],
                        "status_reason": rec["status_reason"],
                        "expires_in_seconds": remaining,
                    }
                )
        return items

    def resolve(self, request_id: str, approved: bool) -> bool:
        with self._lock:
            rec = self._pending.get(request_id)
            if not rec:
                return False
            rec["approved"] = bool(approved)
            rec["event"].set()
        logger.info("Solicitação remota resolvida (id=%s, approved=%s)", request_id, approved)
        return True


def _get_configured_api_token() -> str:
    token = os.getenv("JARVIS_API_TOKEN", "").strip()
    if not token or token.lower().startswith("gere_um_token"):
        raise RuntimeError(
            "JARVIS_API_TOKEN não configurado no .env. Defina um token forte antes de iniciar a API."
        )
    return token


def _verify_bearer_token(
    credentials: HTTPAuthorizationCredentials | None = Depends(_BEARER_SCHEME),
) -> str:
    expected_token = _get_configured_api_token()
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token de autenticação ausente.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not hmac.compare_digest(credentials.credentials, expected_token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Token de autenticação inválido.",
        )
    return credentials.credentials


def _resolve_api_memory_store(request: Request) -> MemoryStore:
    active_brain = getattr(request.app.state, "brain", None)
    store = getattr(active_brain, "memory_store", None)
    if isinstance(store, MemoryStore):
        return store
    return get_memory_store()


def create_app(brain: JarvisBrain | None = None, approval_timeout: float = 60.0) -> FastAPI:
    """Cria a aplicação FastAPI desacoplada com autenticação Bearer, memória e fila remota de aprovação."""
    approval_manager = RemoteApprovalManager(timeout_seconds=approval_timeout)
    brain_lock = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _get_configured_api_token()
        owns_brain = brain is None
        active_brain = brain if brain is not None else JarvisBrain()
        app.state.brain = active_brain
        app.state.brain_lock = brain_lock
        app.state.approvals = approval_manager
        set_approval_handler(approval_manager.request_approval)
        brain_store = getattr(active_brain, "memory_store", None)
        if isinstance(brain_store, MemoryStore):
            set_memory_store(brain_store)
        logger.info("Servidor FastAPI do J.A.R.V.I.S. iniciado.")
        try:
            yield
        finally:
            set_approval_handler(None)
            set_memory_store(None)
            stop_background_monitor()
            if owns_brain and active_brain is not None:
                active_brain.close()
            logger.info("Servidor FastAPI do J.A.R.V.I.S. encerrado.")

    app = FastAPI(
        title="J.A.R.V.I.S. Remote API",
        version="2.0.0",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )

    @app.get("/", include_in_schema=False)
    async def serve_pwa_index():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/manifest.json", include_in_schema=False)
    async def serve_pwa_manifest():
        return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")

    @app.get("/sw.js", include_in_schema=False)
    async def serve_pwa_sw():
        return FileResponse(STATIC_DIR / "sw.js", media_type="application/javascript")

    @app.get("/api/health")
    async def api_health(request: Request, _token: str = Depends(_verify_bearer_token)):
        active_brain: JarvisBrain = request.app.state.brain
        health = await asyncio.to_thread(get_jarvis_health)
        return {
            "status": "ok",
            "provider": active_brain.provider,
            "gemini_model": active_brain.gemini_model,
            "groq_model": active_brain.groq_model,
            "pending_approvals": len(request.app.state.approvals.list_pending()),
            "telemetry": health,
        }

    @app.post("/api/chat", response_model=ChatResponse)
    async def api_chat(
        payload: ChatRequest,
        request: Request,
        _token: str = Depends(_verify_bearer_token),
    ):
        clean_msg = payload.message.strip()
        if not clean_msg:
            raise HTTPException(status_code=400, detail="A mensagem não pode estar vazia.")

        active_brain: JarvisBrain = request.app.state.brain
        lock: asyncio.Lock = request.app.state.brain_lock

        start = time.perf_counter()
        async with lock:
            reply = await asyncio.to_thread(active_brain.think, clean_msg)
        elapsed_ms = round((time.perf_counter() - start) * 1000, 1)

        return ChatResponse(
            reply=reply,
            provider=active_brain.last_provider if isinstance(getattr(active_brain, "last_provider", None), str) else active_brain.provider,
            latency_ms=elapsed_ms,
        )

    @app.post("/api/reset")
    async def api_reset(request: Request, _token: str = Depends(_verify_bearer_token)):
        active_brain: JarvisBrain = request.app.state.brain
        lock: asyncio.Lock = request.app.state.brain_lock
        async with lock:
            result = await asyncio.to_thread(active_brain.reset_memory)
        body: dict[str, Any] = {"status": "ok", "message": "Memória de curto prazo reiniciada."}
        if isinstance(result, dict):
            body["archived"] = bool(result.get("archived", False))
            if result.get("summary"):
                body["summary_title"] = result["summary"]["title"]
        return body

    @app.get("/api/memory")
    async def api_get_memory(request: Request, _token: str = Depends(_verify_bearer_token)):
        store = _resolve_api_memory_store(request)
        facts = await asyncio.to_thread(store.list_facts, 100)
        summaries = await asyncio.to_thread(store.list_summaries, 50)
        active_session = await asyncio.to_thread(store.get_latest_active_session)
        return {
            "facts": facts,
            "summaries": summaries,
            "active_session": active_session,
        }

    @app.delete("/api/memory/facts/{key}")
    async def api_delete_fact(
        key: str,
        request: Request,
        _token: str = Depends(_verify_bearer_token),
    ):
        store = _resolve_api_memory_store(request)
        deleted = await asyncio.to_thread(store.delete_fact, key)
        if not deleted:
            raise HTTPException(status_code=404, detail="Fato não encontrado.")
        active_brain = request.app.state.brain
        if hasattr(active_brain, "_refresh_system_prompt") and callable(active_brain._refresh_system_prompt):
            async with request.app.state.brain_lock:
                await asyncio.to_thread(active_brain._refresh_system_prompt)
        return {"status": "ok", "deleted_key": key}

    @app.delete("/api/memory/summaries/{summary_id}")
    async def api_delete_summary(
        summary_id: int,
        request: Request,
        _token: str = Depends(_verify_bearer_token),
    ):
        store = _resolve_api_memory_store(request)
        deleted = await asyncio.to_thread(store.delete_summary, summary_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Página de resumo não encontrada.")
        active_brain = request.app.state.brain
        if hasattr(active_brain, "_refresh_system_prompt") and callable(active_brain._refresh_system_prompt):
            async with request.app.state.brain_lock:
                await asyncio.to_thread(active_brain._refresh_system_prompt)
        return {"status": "ok", "deleted_summary_id": summary_id}

    @app.get("/api/approvals")
    async def api_list_approvals(request: Request, _token: str = Depends(_verify_bearer_token)):
        return {"pending": request.app.state.approvals.list_pending()}

    @app.post("/api/approvals/{request_id}")
    async def api_resolve_approval(
        request_id: str,
        decision: ApprovalDecisionRequest,
        request: Request,
        _token: str = Depends(_verify_bearer_token),
    ):
        resolved = request.app.state.approvals.resolve(request_id, decision.approved)
        if not resolved:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"status": "not_found", "message": "Solicitação inexistente ou já expirada."},
            )
        return {"status": "ok", "id": request_id, "approved": decision.approved}

    return app


def run_server() -> None:
    load_dotenv()
    host = os.getenv("JARVIS_API_HOST", "127.0.0.1").strip()
    port = int(os.getenv("JARVIS_API_PORT", "8000"))
    app = create_app()
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    run_server()
