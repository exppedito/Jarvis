import logging
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

_LOGGER_LOCK = threading.Lock()


class _WindowsSafeRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler resiliente a bloqueios transitórios de arquivo no Windows (WinError 32)."""

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except PermissionError:
            if self.stream is None or self.stream.closed:
                self.stream = self._open()


def get_logger(name: str = "jarvis") -> logging.Logger:
    """Configura logger rotativo único em logs/jarvis.log sem duplicar file handles."""
    root_logger = logging.getLogger("jarvis")

    with _LOGGER_LOCK:
        has_file_handler = any(
            isinstance(h, _WindowsSafeRotatingFileHandler)
            for h in root_logger.handlers
        )
        if not has_file_handler:
            root_logger.setLevel(logging.INFO)
            root_logger.propagate = False

            root_dir = Path(__file__).resolve().parents[2]
            logs_dir = root_dir / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            log_file = logs_dir / "jarvis.log"

            file_handler = _WindowsSafeRotatingFileHandler(
                log_file,
                maxBytes=1_048_576,  # 1 MB por arquivo
                backupCount=3,
                encoding="utf-8",
            )
            formatter = logging.Formatter(
                "%(asctime)s | %(levelname)s | %(name)s | %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
            file_handler.setFormatter(formatter)
            root_logger.addHandler(file_handler)

    if name == "jarvis":
        return root_logger

    child_name = name if name.startswith("jarvis.") else f"jarvis.{name}"
    child_logger = logging.getLogger(child_name)
    child_logger.propagate = True
    return child_logger
