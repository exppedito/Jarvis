import logging
from unittest.mock import patch

from src.utils.logger import _WindowsSafeRotatingFileHandler, get_logger


def test_child_loggers_share_single_root_handler():
    root = get_logger("jarvis")
    child_a = get_logger("jarvis.test_alpha")
    child_b = get_logger("jarvis.test_beta")

    root_file_handlers = [
        h for h in root.handlers if isinstance(h, _WindowsSafeRotatingFileHandler)
    ]
    assert len(root_file_handlers) == 1
    assert not any(isinstance(h, _WindowsSafeRotatingFileHandler) for h in child_a.handlers)
    assert not any(isinstance(h, _WindowsSafeRotatingFileHandler) for h in child_b.handlers)
    assert child_a.propagate is True
    assert child_b.propagate is True


def test_windows_safe_handler_rotates_and_handles_winerror32(tmp_path, capsys):
    log_path = tmp_path / "jarvis.log"
    handler = _WindowsSafeRotatingFileHandler(
        log_path, maxBytes=256, backupCount=2, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(levelname)s | %(name)s | %(message)s"))

    test_logger = logging.getLogger("jarvis.rollover_unit_test")
    test_logger.propagate = False
    test_logger.setLevel(logging.INFO)
    test_logger.addHandler(handler)

    try:
        for i in range(25):
            test_logger.info("Linha de teste de rotacao numero %03d", i)

        assert (tmp_path / "jarvis.log.1").exists()

        with patch("os.rename", side_effect=PermissionError(32, "Arquivo em uso")):
            for i in range(15):
                test_logger.info("Escrita durante bloqueio transitório %03d", i)

        captured = capsys.readouterr()
        assert "Logging error" not in captured.err
        assert log_path.exists()
    finally:
        test_logger.removeHandler(handler)
        handler.close()
