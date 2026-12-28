"""Tests de la journalisation (core.logging_setup)."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

from core.logging_setup import resolve_log_dir, setup_logging


def _managed_handlers() -> list[logging.Handler]:
    return [
        handler
        for handler in logging.getLogger().handlers
        if getattr(handler, "_pdfa_managed", False)
    ]


@pytest.fixture(autouse=True)
def _clean_managed_handlers():
    """Retire les handlers installés par les tests pour ne pas verrouiller de fichier."""
    yield
    root = logging.getLogger()
    for handler in _managed_handlers():
        root.removeHandler(handler)
        handler.close()


class TestResolveLogDir:
    def test_absolute_path_is_returned(self, tmp_path: Path) -> None:
        target = tmp_path / "logs"
        assert resolve_log_dir({"path": str(target)}) == target

    def test_environment_variables_are_expanded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PDFA_TEST_LOG_DIR", str(tmp_path))
        resolved = resolve_log_dir({"path": "%PDFA_TEST_LOG_DIR%\\logs"})
        assert resolved == tmp_path / "logs"

    def test_unresolved_variable_falls_back_to_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
        resolved = resolve_log_dir({"path": "%PDFA_MISSING_VARIABLE%/logs"})
        assert resolved == tmp_path / ".local" / "state" / "PhotogrammetryAnalyser" / "logs"

    def test_unresolved_variable_uses_localappdata_on_windows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        resolved = resolve_log_dir({"path": "%PDFA_MISSING_VARIABLE%/logs"})
        assert resolved == tmp_path / "PhotogrammetryAnalyser" / "logs"

    def test_missing_path_is_expanded_to_cwd(self) -> None:
        assert resolve_log_dir({}) == Path("")


class TestSetupLogging:
    def test_file_handler_configuration(self, tmp_path: Path) -> None:
        config = {
            "logging": {
                "path": str(tmp_path / "logs"),
                "level": "DEBUG",
                "rotation_mb": 2,
                "keep_files": 3,
            }
        }

        log_dir = setup_logging(config, console=False)

        assert log_dir == tmp_path / "logs"
        assert log_dir.is_dir()
        handlers = _managed_handlers()
        assert len(handlers) == 1
        handler = handlers[0]
        assert isinstance(handler, logging.handlers.RotatingFileHandler)
        assert handler.maxBytes == 2 * 1024 * 1024
        assert handler.backupCount == 3
        assert handler.encoding is not None
        assert handler.encoding.lower() == "utf-8"
        assert logging.getLogger().level == logging.DEBUG

    def test_console_handler_is_warning_level(
        self, tmp_path: Path
    ) -> None:
        config = {"logging": {"path": str(tmp_path), "level": "INFO"}}
        setup_logging(config, console=True)

        handlers = _managed_handlers()
        console = [h for h in handlers if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)]
        assert len(console) == 1
        assert console[0].level == logging.WARNING
        assert console[0].stream is sys.stderr

    def test_setup_is_idempotent(self, tmp_path: Path) -> None:
        config = {"logging": {"path": str(tmp_path), "level": "INFO"}}
        setup_logging(config, console=True)
        first = list(_managed_handlers())
        setup_logging(config, console=True)
        second = list(_managed_handlers())

        assert len(second) == 2
        assert all(handler not in first for handler in second)

    def test_messages_are_written_to_file(self, tmp_path: Path) -> None:
        config = {"logging": {"path": str(tmp_path), "level": "INFO"}}
        setup_logging(config, console=False)

        logger = logging.getLogger("tests.logging_setup")
        logger.info("message de test")
        for handler in _managed_handlers():
            handler.flush()

        log_file = tmp_path / "photogrammetry_analyser.log"
        assert log_file.exists()
        assert "message de test" in log_file.read_text(encoding="utf-8")

    def test_unknown_level_falls_back_to_info(self, tmp_path: Path) -> None:
        config = {"logging": {"path": str(tmp_path), "level": "INCONNU"}}
        setup_logging(config, console=False)
        assert logging.getLogger().level == logging.INFO

    def test_unresolved_path_falls_back_to_local_app_data(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        config = {"logging": {"path": "%PDFA_MISSING_LOG_DIR_XYZ%/logs"}}
        log_dir = setup_logging(config, console=False)
        assert log_dir == tmp_path / "PhotogrammetryAnalyser" / "logs"

    def test_zero_keep_files_still_rotates(self, tmp_path: Path) -> None:
        config = {"logging": {"path": str(tmp_path), "level": "INFO", "keep_files": 0}}
        setup_logging(config, console=False)
        handlers = _managed_handlers()
        assert len(handlers) == 1
        handler = handlers[0]
        assert isinstance(handler, logging.handlers.RotatingFileHandler)
        assert handler.backupCount >= 1
