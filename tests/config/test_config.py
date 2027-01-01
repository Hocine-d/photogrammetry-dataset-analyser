"""Tests de la configuration : chargement, fusion, validation, gel."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from config import (
    CONFIG_SCHEMA_VERSION,
    DEFAULTS,
    analysis_config_view,
    deep_merge,
    default_config,
    load_config,
    loader,
    save_config,
    settings_path,
    validate_config,
)
from core.exceptions import ConfigError
from core.immutable import deep_freeze


def test_default_config_is_a_independent_deep_copy() -> None:
    config = default_config()
    config["scan"]["pixel_extensions"].append(".foo")
    config["analysis"]["high_iso_warning_from"] = 12_800
    assert ".foo" not in DEFAULTS["scan"]["pixel_extensions"]
    assert DEFAULTS["analysis"]["high_iso_warning_from"] == 1600
    assert config != DEFAULTS


def test_defaults_expose_all_sections_and_schema_version() -> None:
    assert set(DEFAULTS) == {
        "schema_version",
        "scan",
        "analysis",
        "exiftool",
        "preparation",
        "report",
        "metashape",
        "logging",
    }
    assert DEFAULTS["schema_version"] == CONFIG_SCHEMA_VERSION == 1


def test_deep_merge_is_deep_replaces_lists_and_leaves_base_intact() -> None:
    base = {"a": {"x": 1, "y": 2}, "b": [1, 2], "c": 3}
    override = {"a": {"x": 10}, "b": [9]}
    merged = deep_merge(base, override)
    assert merged == {"a": {"x": 10, "y": 2}, "b": [9], "c": 3}
    assert base == {"a": {"x": 1, "y": 2}, "b": [1, 2], "c": 3}


def test_load_config_absent_file_returns_frozen_defaults(tmp_path: Path) -> None:
    config = load_config(tmp_path / "absent.json")
    assert isinstance(config, MappingProxyType)
    assert isinstance(config["scan"], MappingProxyType)
    assert config["schema_version"] == CONFIG_SCHEMA_VERSION
    assert config["preparation"]["integrity_mode"] == "partial"
    with pytest.raises(TypeError):
        config["schema_version"] = 2  # type: ignore[index]


def test_shipped_settings_file_is_valid() -> None:
    config = load_config(settings_path())
    assert config["analysis"]["read_check_mode"] == "auto"
    assert config["scan"]["pixel_extensions"][0] == ".jpg"


def test_read_check_mode_defaults_to_auto(tmp_path: Path) -> None:
    assert default_config()["analysis"]["read_check_mode"] == "auto"
    assert load_config(tmp_path / "absent.json")["analysis"]["read_check_mode"] == "auto"


def test_user_settings_without_read_check_mode_inherits_auto(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps({"schema_version": 1, "analysis": {"max_workers": 2}}),
        encoding="utf-8",
    )
    config = load_config(settings)
    assert config["analysis"]["read_check_mode"] == "auto"
    assert config["analysis"]["max_workers"] == 2


@pytest.mark.parametrize("explicit_mode", ["full", "header"])
def test_user_settings_explicit_read_check_mode_is_preserved(
    tmp_path: Path, explicit_mode: str
) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps({"schema_version": 1, "analysis": {"read_check_mode": explicit_mode}}),
        encoding="utf-8",
    )
    config = load_config(settings)
    assert config["analysis"]["read_check_mode"] == explicit_mode


@pytest.mark.parametrize("mode", ["auto", "full", "header"])
def test_validate_config_accepts_read_check_modes(mode: str) -> None:
    config = default_config()
    config["analysis"]["read_check_mode"] = mode
    validate_config(config)


@pytest.mark.parametrize("mode", ["partial", "AUTO", " full ", None, ""])
def test_validate_config_rejects_invalid_read_check_modes(mode: Any) -> None:
    config = default_config()
    config["analysis"]["read_check_mode"] = mode
    with pytest.raises(ConfigError):
        validate_config(config)


def test_load_config_merges_user_file(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps({"schema_version": 1, "analysis": {"high_iso_warning_from": 3200}}),
        encoding="utf-8",
    )
    config = load_config(settings)
    assert config["analysis"]["high_iso_warning_from"] == 3200
    assert config["analysis"]["burst_interval_seconds"] == 1.0
    assert config["scan"]["pixel_extensions"][0] == ".jpg"


@pytest.mark.parametrize(
    "content",
    ["{not json", "[]", "42"],
    ids=["invalid-json", "json-array", "json-number"],
)
def test_load_config_rejects_malformed_file(tmp_path: Path, content: str) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(settings)


def test_load_config_rejects_bad_schema_version(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"schema_version": 2}), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(settings)


def test_load_config_clamps_zero_keep_files_to_one_and_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps({"schema_version": 1, "logging": {"keep_files": 0}}),
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING, logger="config.loader"):
        config = load_config(settings)
    assert config["logging"]["keep_files"] == 1
    assert any(
        record.levelname == "WARNING" and "keep_files" in record.message
        for record in caplog.records
    )


def test_validate_config_accepts_defaults() -> None:
    validate_config(default_config())


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("analysis", "read_check_mode", "partial"),
        ("analysis", "high_iso_warning_from", True),
        ("analysis", "high_iso_warning_from", 0),
        ("analysis", "burst_min_length", 1),
        ("analysis", "regularity_significant_coverage", 0),
        ("analysis", "regularity_significant_coverage", 1.01),
        ("analysis", "max_workers", 0),
        ("scan", "pixel_extensions", ["jpg"]),
        ("scan", "metadata_only_extensions", []),
        ("preparation", "integrity_mode", "quick"),
        ("preparation", "extension_case", "lower"),
        ("report", "html_table_max_rows", 0),
        ("exiftool", "batch_size", 0),
        ("metashape", "headless_timeout_seconds", 0),
        ("logging", "level", "VERBOSE"),
        ("logging", "keep_files", -1),
    ],
)
def test_validate_config_rejects_invalid_values(
    section: str, key: str, value: object
) -> None:
    config = default_config()
    config[section][key] = value
    with pytest.raises(ConfigError):
        validate_config(config)


def test_validate_config_handles_arbitrarily_large_integers(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps({
            "schema_version": 1,
            "analysis": {"aperture_warning_from": 10**400},
        }),
        encoding="utf-8",
    )
    config = load_config(settings)
    assert config["analysis"]["aperture_warning_from"] == 10**400

    config = default_config()
    config["analysis"]["regularity_significant_coverage"] = 10**400
    with pytest.raises(ConfigError, match="regularity_significant_coverage"):
        validate_config(config)


def test_validate_config_rejects_absolute_rejected_path() -> None:
    config = default_config()
    config["preparation"]["move_rejected_to"] = str(Path.cwd().anchor)
    with pytest.raises(ConfigError):
        validate_config(config)


def test_validate_config_only_warns_on_unknown_key(caplog: pytest.LogCaptureFixture) -> None:
    config = default_config()
    config["unknown_section"] = {"anything": True}
    validate_config(config)
    assert any("unknown_section" in record.message for record in caplog.records)


def test_save_config_roundtrip_without_bom(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    save_config(default_config(), path)
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    payload = json.loads(raw.decode("utf-8"))
    assert payload["schema_version"] == CONFIG_SCHEMA_VERSION
    assert load_config(path) == deep_freeze(default_config())


def test_save_config_forces_current_schema_version(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    config = default_config()
    config["schema_version"] = 999
    save_config(config, path)
    assert json.loads(path.read_text(encoding="utf-8"))["schema_version"] == CONFIG_SCHEMA_VERSION


def test_save_config_fsyncs_parent_directory_after_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, Path]] = []
    real_replace = loader.os.replace

    def spy_replace(src: Any, dst: Any) -> None:
        events.append(("replace", Path(dst)))
        real_replace(src, dst)

    def spy_fsync(path: Path) -> None:
        events.append(("fsync", Path(path)))

    monkeypatch.setattr(loader.os, "replace", spy_replace)
    monkeypatch.setattr(loader, "fsync_directory", spy_fsync, raising=False)
    target = tmp_path / "settings.json"
    save_config(default_config(), target)
    assert events == [("replace", target), ("fsync", tmp_path)]


def test_analysis_config_view_keeps_only_scan_and_analysis() -> None:
    view = analysis_config_view(default_config())
    assert set(view) == {"scan", "analysis"}
    assert isinstance(view, MappingProxyType)
    assert isinstance(view["analysis"], MappingProxyType)
    assert isinstance(view["scan"]["pixel_extensions"], tuple)
    assert view["analysis"]["read_check_mode"] == "auto"


def test_parallelism_and_exiftool_pool_defaults_are_valid() -> None:
    cfg = default_config()
    assert cfg["analysis"]["io_workers"] is None
    assert cfg["exiftool"]["read_transport"] == "stay_open"
    assert cfg["exiftool"]["read_workers"] is None
    assert cfg["exiftool"]["write_workers"] is None
    assert cfg["exiftool"]["read_chunk_size"] == 50
    assert cfg["exiftool"]["stay_open_timeout_seconds"] == 30.0
    validate_config(cfg)

    cfg["exiftool"]["read_transport"] = "batch"
    cfg["analysis"]["max_workers"] = 4
    cfg["exiftool"]["read_workers"] = 8
    cfg["exiftool"]["write_workers"] = 2
    cfg["analysis"]["io_workers"] = 6
    validate_config(cfg)


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("analysis", "io_workers", 0),
        ("analysis", "io_workers", True),
        ("exiftool", "read_transport", "process"),
        ("exiftool", "read_workers", 0),
        ("exiftool", "write_workers", True),
        ("exiftool", "read_chunk_size", 0),
        ("exiftool", "read_chunk_size", 2001),
        ("exiftool", "stay_open_timeout_seconds", 0),
        ("exiftool", "stay_open_timeout_seconds", -1.0),
    ],
)
def test_new_parallelism_keys_reject_invalid_values(
    section: str, key: str, value: object
) -> None:
    cfg = default_config()
    cfg[section][key] = value
    with pytest.raises(ConfigError):
        validate_config(cfg)
