"""Tests du point d'entrée de l'application (main.main)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

import main as main_module


def _install_fake_ui(
    monkeypatch: pytest.MonkeyPatch, *, available: bool = True
) -> dict[str, Any]:
    created: dict[str, Any] = {"from_config_calls": 0}

    class FakeApplication:
        def __init__(self, argv: list[str]) -> None:
            created["argv"] = list(argv)

        def setApplicationName(self, name: str) -> None:
            created["app_name"] = name

        def setWindowIcon(self, icon: object) -> None:
            created["window_icon"] = icon

        def exec(self) -> int:
            created["exec"] = True
            return 7

    class FakeIcon:
        def __init__(self, path: str) -> None:
            self.path = path

        def isNull(self) -> bool:
            return False

    class FakeWindow:
        def __init__(
            self, config: object, *, exiftool_client: object | None = None
        ) -> None:
            created["config"] = config
            created["exiftool_client"] = exiftool_client

        def show(self) -> None:
            created["shown"] = True

    class FakeExifToolClient:
        def __init__(self) -> None:
            self.available = available

        @classmethod
        def from_config(cls, _config: object) -> FakeExifToolClient:
            created["from_config_calls"] += 1
            return cls()

    import gui.main_window as gui_main_window
    from readers import exiftool_client

    monkeypatch.setattr(main_module, "QApplication", FakeApplication)
    monkeypatch.setattr(main_module, "QIcon", FakeIcon)
    monkeypatch.setattr(main_module, "_configure_windows_app_id", lambda: None)
    monkeypatch.setattr(gui_main_window, "MainWindow", FakeWindow)
    monkeypatch.setattr(exiftool_client, "ExifToolClient", FakeExifToolClient)
    return created


@pytest.mark.parametrize("available", [True, False])
def test_main_creates_single_exiftool_client_and_reuses_its_status(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    available: bool,
) -> None:
    created = _install_fake_ui(monkeypatch, available=available)
    config: dict[str, Any] = {"logging": {}}
    monkeypatch.setattr(main_module, "load_config", lambda: config)
    monkeypatch.setattr(main_module, "setup_logging", lambda _config: "logs")

    with caplog.at_level(logging.WARNING, logger="main"):
        result = main_module.main()

    assert result == 7
    assert created["shown"] is True
    assert created["from_config_calls"] == 1
    client = created["exiftool_client"]
    assert client is not None
    assert client.available is available
    warnings = [
        record
        for record in caplog.records
        if record.name == "main" and "ExifTool indisponible" in record.message
    ]
    assert bool(warnings) is (not available)


def test_main_falls_back_to_console_when_logging_setup_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    created = _install_fake_ui(monkeypatch)
    config: dict[str, Any] = {"logging": {}}
    monkeypatch.setattr(main_module, "load_config", lambda: config)

    def failing_setup(_config: object) -> object:
        raise OSError("disque plein")

    monkeypatch.setattr(main_module, "setup_logging", failing_setup)

    with caplog.at_level(logging.WARNING, logger="main"):
        result = main_module.main()

    assert result == 7
    assert created["shown"] is True
    assert created["exec"] is True
    assert created["config"] is config
    assert any(
        record.name == "main"
        and record.levelname == "WARNING"
        and "repli console" in record.message
        for record in caplog.records
    )
    managed = [
        handler
        for handler in logging.getLogger().handlers
        if getattr(handler, "_pdfa_managed", False)
    ]
    assert any(
        isinstance(handler, logging.StreamHandler)
        and not isinstance(handler, logging.FileHandler)
        for handler in managed
    )


def test_main_sets_window_icon_when_file_exists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    created = _install_fake_ui(monkeypatch)
    icon_file = tmp_path / "icon.svg"
    icon_file.write_text("<svg/>", encoding="utf-8")
    monkeypatch.setattr(main_module, "_APP_ICON_PATH", icon_file)
    monkeypatch.setattr(main_module, "load_config", lambda: {"logging": {}})
    monkeypatch.setattr(main_module, "setup_logging", lambda _config: "logs")

    result = main_module.main()

    assert result == 7
    assert created["window_icon"].path == str(icon_file)


def test_main_skips_window_icon_when_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    created = _install_fake_ui(monkeypatch)
    monkeypatch.setattr(main_module, "_APP_ICON_PATH", tmp_path / "absent.svg")
    monkeypatch.setattr(main_module, "load_config", lambda: {"logging": {}})
    monkeypatch.setattr(main_module, "setup_logging", lambda _config: "logs")

    result = main_module.main()

    assert result == 7
    assert "window_icon" not in created


def test_main_skips_window_icon_when_icon_is_null(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    created = _install_fake_ui(monkeypatch)
    icon_file = tmp_path / "broken.svg"
    icon_file.write_text("not-an-svg", encoding="utf-8")

    class NullIcon:
        def __init__(self, _path: str) -> None:
            pass

        def isNull(self) -> bool:
            return True

    monkeypatch.setattr(main_module, "QIcon", NullIcon)
    monkeypatch.setattr(main_module, "_APP_ICON_PATH", icon_file)
    monkeypatch.setattr(main_module, "load_config", lambda: {"logging": {}})
    monkeypatch.setattr(main_module, "setup_logging", lambda _config: "logs")

    result = main_module.main()

    assert result == 7
    assert "window_icon" not in created