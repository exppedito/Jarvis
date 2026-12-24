"""Launcher headless para o servidor FastAPI do J.A.R.V.I.S. via pythonw.exe."""
from datetime import datetime
import os
from pathlib import Path
import sys
import traceback

ROOT_DIR = Path(__file__).resolve().parents[1]
LOG_DIR = ROOT_DIR / "logs"
LOG_FILE = LOG_DIR / "daemon.log"
PID_FILE = LOG_DIR / "daemon.pid"
MAX_LOG_BYTES = 5 * 1024 * 1024


def _prepare_log_stream():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if LOG_FILE.exists() and LOG_FILE.stat().st_size >= MAX_LOG_BYTES:
        backup = LOG_DIR / "daemon.log.1"
        try:
            if backup.exists():
                backup.unlink()
            LOG_FILE.rename(backup)
        except OSError:
            pass
    return open(LOG_FILE, "a", encoding="utf-8", errors="replace", buffering=1)


def main() -> None:
    os.chdir(ROOT_DIR)
    if str(ROOT_DIR) not in sys.path:
        sys.path.insert(0, str(ROOT_DIR))

    log_stream = _prepare_log_stream()
    sys.stdout = log_stream
    sys.stderr = log_stream

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"\n=== [{timestamp}] JARVIS daemon iniciando (PID={os.getpid()}) ===")
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")

    try:
        from dotenv import load_dotenv
        import uvicorn
        from src.api.server import create_app

        load_dotenv(ROOT_DIR / ".env")
        host = os.getenv("JARVIS_API_HOST", "127.0.0.1").strip()
        port = int(os.getenv("JARVIS_API_PORT", "8000"))

        print(f"=== Bind configurado: http://{host}:{port} ===")
        app = create_app()
        uvicorn.run(
            app,
            host=host,
            port=port,
            log_level="info",
            use_colors=False,
            access_log=True,
        )
    except Exception:
        print("=== ERRO FATAL NO DAEMON ===")
        traceback.print_exc()
        raise
    finally:
        end_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"=== [{end_ts}] JARVIS daemon encerrado (PID={os.getpid()}) ===")
        try:
            if PID_FILE.exists() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
                PID_FILE.unlink()
        except OSError:
            pass
        try:
            log_stream.flush()
            log_stream.close()
        except OSError:
            pass


if __name__ == "__main__":
    main()
