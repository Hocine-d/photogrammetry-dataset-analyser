"""Tests Metashape — détection, versions, éditions et validation des chemins.

Distinction API publique / helpers internes :
- API publique : ``parse_version``, ``metashape_version``,
  ``metashape_product_name``, ``is_standard_edition``, ``is_api_version_1x``,
  ``detect_metashape``, ``detect_installation``, ``find_metashape_executable``
  et ``find_project`` ;
- helpers internes (testés directement ou via ``monkeypatch``) : validation et
  confinement (``_validate_dataset_name``, ``_is_safe_root_filename``,
  ``_resolve_prep_dir``, ``_resolve_executable_arg``), collecte des candidats
  (``_collect_candidates``), lecture du registre et des versions (``_section``,
  ``_safe_int``, ``_read_uninstall_version``, ``_detect_edition``,
  ``_is_metashape_running``, ``_installation_context``,
  ``_parse_display_icon_path``, ``_headless_timeout_seconds``,
  ``_creationflags_no_window``, ``_explicit_executable``, ``_norm_win_path``,
  ``_reg_query_str``, ``_is_placeholder_exe_version``).
"""

from __future__ import annotations

import math
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from core.exceptions import MetashapeNotFoundError
from services import metashape_launcher
from services.metashape_launcher import (
    MetashapeEdition,
    _collect_candidates,
    _creationflags_no_window,
    _detect_edition,
    _explicit_executable,
    _headless_timeout_seconds,
    _installation_context,
    _is_metashape_running,
    _is_placeholder_exe_version,
    _is_safe_root_filename,
    _norm_win_path,
    _parse_display_icon_path,
    _read_uninstall_version,
    _reg_query_str,
    _resolve_executable_arg,
    _resolve_prep_dir,
    _safe_int,
    _section,
    _validate_dataset_name,
    detect_installation,
    detect_metashape,
    find_metashape_executable,
    find_project,
    is_api_version_1x,
    is_standard_edition,
    metashape_product_name,
    metashape_version,
    parse_version,
)

# reset_launched_registry est une fixture autouse : importée pour être découverte par pytest.
from tests.services.metashape_helpers import (
    _FakeWinreg,
    _isolate_env,
    installation,
    reset_launched_registry,  # noqa: F401
    write_exe,
)


class TestParseVersion:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("2.2.1.19036", (2, 2, 1, 19036)),
            ("Metashape 2.2", (2, 2)),
            ("v1.8.5 build 7", (1, 8, 5)),
            ("1", (1,)),
            ("", ()),
            (None, ()),
            ("aucune version", ()),
        ],
    )
    def test_parse_version(self, text: str | None, expected: tuple[int, ...]) -> None:
        assert parse_version(text) == expected

    def test_versions_compare_lexicographically(self) -> None:
        assert parse_version("2.2") > parse_version("1.8")
        assert parse_version("2.2.1") > parse_version("2.2")


class TestEdition:
    @pytest.mark.parametrize(
        ("edition", "can_create", "label"),
        [
            (MetashapeEdition.PRO, True, "Professionnelle"),
            (MetashapeEdition.STANDARD, False, "Standard"),
            (MetashapeEdition.UNKNOWN, True, "Inconnue"),
        ],
    )
    def test_properties(
        self, edition: MetashapeEdition, can_create: bool, label: str
    ) -> None:
        assert edition.can_create_project is can_create
        assert edition.label == label

    def test_installation_properties(self) -> None:
        item = installation(
            Path("metashape.exe"),
            version="2.2.1.19036",
            edition=MetashapeEdition.STANDARD,
        )
        assert item.version_tuple == (2, 2, 1, 19036)
        assert item.can_create_project is False
        assert item.source == "config"

    def test_unknown_version_tuple_is_empty(self) -> None:
        assert installation(Path("a.exe"), version=None).version_tuple == ()


class TestSecurityAndValidation:
    def test_section_and_safe_int_rejects_booleans(self) -> None:
        assert _section(None, "metashape") == {}
        assert _section({"metashape": "bad"}, "metashape") == {}
        assert _section({"metashape": {"k": 1}}, "metashape") == {"k": 1}

        assert _safe_int(True, default=-1) == -1
        assert _safe_int(False, default=9) == 9
        assert _safe_int(None, default=5) == 5
        assert _safe_int("abc", default=7) == 7
        assert _safe_int("42") == 42
        assert _safe_int(18) == 18

    def test_validate_dataset_name_and_find_project(self, tmp_path: Path) -> None:
        assert _validate_dataset_name("  chantier_2026.a  ") == "chantier_2026.a"
        project = find_project(tmp_path, "  Trip ")
        assert project == tmp_path / "Trip.psx"
        assert not project.exists()

    @pytest.mark.parametrize(
        "invalid_name",
        [
            123,
            "",
            "   ",
            "a" * 101,
            ".",
            "..",
            "a\nb",
            "bad\x00name",
            "a/b",
            "a\\b",
            "a:b",
            "a*b",
            "a?b",
            'a"b',
            "a<b",
            "a>b",
            "a|b",
            "fin.",
            "-option",
            "C:proj",
            "CON",
            "con.txt",
            "NUL",
            "COM1",
            "LPT9",
        ],
    )
    def test_invalid_dataset_names_rejected(
        self, tmp_path: Path, invalid_name: Any
    ) -> None:
        with pytest.raises(ValueError):
            _validate_dataset_name(invalid_name)
        with pytest.raises(ValueError):
            find_project(tmp_path, invalid_name)

    def test_is_safe_root_filename(self) -> None:
        assert _is_safe_root_filename("IMG_0001.JPG") is True
        assert _is_safe_root_filename("a.b.tif") is True

        for bad in (
            "",
            ".",
            "..",
            "sub/a.jpg",
            "sub\\a.jpg",
            "a\nb.jpg",
            "a\x00.jpg",
            "a:b.jpg",
            "a.jpg ",
            "a.jpg.",
            "C:a.jpg",
            "CON.jpg",
            "nul.tif",
            "COM4.png",
            "LPT1",
        ):
            assert _is_safe_root_filename(bad) is False
        assert _is_safe_root_filename(None) is False  # type: ignore[arg-type]

    def test_resolve_prep_dir_valid_and_invalid(self, tmp_path: Path) -> None:
        source = tmp_path / "source"
        source.mkdir()

        assert _resolve_prep_dir(source, None) == source.resolve() / "_prep"
        assert _resolve_prep_dir(
            source, {"preparation": {"prep_dir": "sub/_prep/"}}
        ) == source.resolve() / "sub" / "_prep"
        assert _resolve_prep_dir(
            source, {"preparation": {"prep_dir": "sub\\_prep"}}
        ) == source.resolve() / "sub" / "_prep"

        for invalid in (
            "",
            "   ",
            "/",
            ".",
            "..",
            "../outside",
            "sub/../prep",
            "/abs/prep",
            r"C:\abs\prep",
            "C:prep",
            "prep.",
            "NUL",
            "_prep/CON",
            "a:b",
            r"\\server\share",
            123,
        ):
            with pytest.raises(ValueError):
                _resolve_prep_dir(source, {"preparation": {"prep_dir": invalid}})

    def test_resolve_prep_dir_and_find_project_reject_symlink_escape(
        self, tmp_path: Path
    ) -> None:
        source = tmp_path / "source"
        outside = tmp_path / "outside"
        source.mkdir()
        outside.mkdir()

        prep_link = source / "_prep"
        psx_link = source / "escape.psx"
        outside_psx = outside / "escape.psx"
        outside_psx.write_text("", encoding="utf-8")
        try:
            prep_link.symlink_to(outside, target_is_directory=True)
            psx_link.symlink_to(outside_psx)
        except (OSError, NotImplementedError):
            pytest.skip("Création de liens symboliques non autorisée sur cet environnement.")

        with pytest.raises(ValueError):
            _resolve_prep_dir(source, {"preparation": {"prep_dir": "_prep"}})
        with pytest.raises(ValueError):
            find_project(source, "escape")

    def test_resolve_executable_arg_and_headless_timeout_validation(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        abs_exe = (tmp_path / "metashape.exe").resolve()
        assert _resolve_executable_arg(abs_exe) == abs_exe
        assert _resolve_executable_arg(Path("bin/metashape.exe")) == Path(
            os.path.abspath("bin/metashape.exe")
        )
        assert _resolve_executable_arg(Path("metashape_cmd_only")) == Path(
            "metashape_cmd_only"
        )

        assert (
            _headless_timeout_seconds({"metashape": {"headless_timeout_seconds": 120}})
            == 120.0
        )
        assert (
            _headless_timeout_seconds(
                {"metashape": {"headless_timeout_seconds": "45.5"}}
            )
            == 45.5
        )

        with caplog.at_level("WARNING"):
            for bad in (True, False, "abc", 0, -5, math.nan, math.inf):
                assert (
                    _headless_timeout_seconds(
                        {"metashape": {"headless_timeout_seconds": bad}}
                    )
                    == 600.0
                )
        assert "Timeout headless" in caplog.text


class TestPlaceholderVersion:
    @pytest.mark.parametrize(
        ("version", "expected"),
        [
            (None, True),
            ("", True),
            ("  ", False),
            ("1.0.0.1", True),
            ("1.0.0.0", True),
            ("2.2.1", False),
            ("1.8.5", False),
            ("1.0.0.1.0", False),
        ],
    )
    def test_is_placeholder(self, version: str | None, expected: bool) -> None:
        assert _is_placeholder_exe_version(version) is expected


class TestMetashapeVersion:
    def test_exe_version_is_used(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            metashape_launcher, "get_exe_version_string", lambda path, query: "2.2.1"
        )
        monkeypatch.setattr(
            metashape_launcher,
            "read_uninstall_version",
            lambda _path: pytest.fail("read_uninstall_version ne doit pas être appelé"),
        )
        assert metashape_version(Path("a.exe")) == "2.2.1"

    def test_placeholder_falls_back_to_uninstall(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            metashape_launcher, "get_exe_version_string", lambda path, query: "1.0.0.1"
        )
        monkeypatch.setattr(
            metashape_launcher, "read_uninstall_version", lambda path: "2.2.1"
        )
        assert metashape_version(Path("a.exe")) == "2.2.1"

    def test_product_name_queries_product(self, monkeypatch: pytest.MonkeyPatch) -> None:
        queries: list[str] = []

        def fake(_path, query):
            queries.append(query)
            return "Agisoft Metashape Pro"

        monkeypatch.setattr(metashape_launcher, "get_exe_version_string", fake)
        assert metashape_product_name(Path("a.exe")) == "Agisoft Metashape Pro"
        assert queries == ["ProductName"]

    def test_standard_and_api_checks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            metashape_launcher,
            "metashape_product_name",
            lambda path: "Agisoft Metashape Standard",
        )
        assert is_standard_edition(Path("a.exe")) is True

        monkeypatch.setattr(
            metashape_launcher,
            "metashape_version",
            lambda path: "1.8.5",
        )
        assert is_api_version_1x(Path("a.exe")) is True
        monkeypatch.setattr(metashape_launcher, "metashape_version", lambda path: "2.0")
        assert is_api_version_1x(Path("a.exe")) is False
        monkeypatch.setattr(metashape_launcher, "metashape_version", lambda path: None)
        assert is_api_version_1x(Path("a.exe")) is False


class TestEditionDetection:
    @pytest.mark.parametrize(
        ("product", "path", "source", "expected"),
        [
            (
                "Agisoft Metashape Professional",
                Path("C:/Agisoft/Metashape/metashape.exe"),
                "",
                MetashapeEdition.PRO,
            ),
            (
                "Agisoft Metashape Standard",
                Path("C:/Agisoft/Metashape Pro/metashape.exe"),
                "",
                MetashapeEdition.STANDARD,
            ),
            (
                "Agisoft Metashape",
                Path("C:/Agisoft/Metashape Pro/metashape.exe"),
                "standard",
                MetashapeEdition.PRO,
            ),
            (
                "Agisoft Metashape",
                Path("C:/Agisoft/Metashape/metashape.exe"),
                "registry:SOFTWARE\\Agisoft\\Metashape Pro",
                MetashapeEdition.PRO,
            ),
            (
                "Agisoft Metashape",
                Path("C:/Agisoft/Metashape/metashape.exe"),
                "registry:SOFTWARE\\Agisoft\\Metashape",
                MetashapeEdition.STANDARD,
            ),
            (
                "Agisoft Metashape",
                Path("C:/Agisoft/Metashape/metashape.exe"),
                "standard",
                MetashapeEdition.UNKNOWN,
            ),
            (
                None,
                Path("C:/Agisoft/Metashape/metashape.exe"),
                "registry:SOFTWARE\\Agisoft\\Metashape Pro",
                MetashapeEdition.PRO,
            ),
            (
                None,
                Path("C:/Agisoft/Metashape Pro/metashape.exe"),
                "",
                MetashapeEdition.PRO,
            ),
            (
                None,
                Path("C:/Program Files/Agisoft/Metashape/metashape.exe"),
                "",
                MetashapeEdition.STANDARD,
            ),
            (
                None,
                Path("C:/Program Files/Agisoft Metashape/metashape.exe"),
                "",
                MetashapeEdition.STANDARD,
            ),
            (
                None,
                Path("D:/outils/metashape.exe"),
                "",
                MetashapeEdition.UNKNOWN,
            ),
        ],
    )
    def test_detection_matrix(
        self,
        product: str | None,
        path: Path,
        source: str,
        expected: MetashapeEdition,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            metashape_launcher, "metashape_product_name", lambda _path: product
        )
        assert _detect_edition(path, source) is expected


class TestPathHelpersAndWindowsRegistry:
    def test_norm_win_path_expands_and_normalizes(self) -> None:
        result = _norm_win_path(Path("dossier/../fichier.exe"))
        assert result == os.path.normcase(os.path.abspath("fichier.exe"))

    def test_explicit_executable_file_and_quotes(self, tmp_path: Path) -> None:
        exe = write_exe(tmp_path / "metashape.exe")
        assert _explicit_executable(str(exe)) == exe
        assert _explicit_executable(f'  "{exe}"  ') == exe
        assert _explicit_executable("") is None
        assert _explicit_executable("   ") is None

    def test_explicit_executable_directory_win_and_linux(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exe = write_exe(tmp_path / "metashape.exe")
        sh = write_exe(tmp_path / "metashape.sh")

        monkeypatch.setattr(metashape_launcher.sys, "platform", "win32")
        assert _explicit_executable(str(tmp_path)) == exe
        exe.unlink()
        assert _explicit_executable(str(tmp_path)) is None

        monkeypatch.setattr(metashape_launcher.sys, "platform", "linux")
        assert _explicit_executable(str(tmp_path)) == sh

    def test_explicit_executable_missing(self, tmp_path: Path) -> None:
        assert _explicit_executable(str(tmp_path / "absent.exe")) is None

    def test_explicit_executable_expands_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exe = write_exe(tmp_path / "metashape.exe")
        monkeypatch.setenv("METASHAPE_TEST_DIR", str(tmp_path))
        assert _explicit_executable("$METASHAPE_TEST_DIR/metashape.exe") == exe

    def test_creationflags_no_window(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(metashape_launcher.sys, "platform", "win32")
        monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
        assert _creationflags_no_window() == subprocess.CREATE_NO_WINDOW
        monkeypatch.setattr(metashape_launcher.sys, "platform", "linux")
        assert _creationflags_no_window() == 0

    def test_windows_only_helpers_return_none_off_windows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(metashape_launcher.sys, "platform", "linux")
        assert metashape_launcher._get_exe_version_string(Path("a.exe")) is None
        assert metashape_launcher._is_metashape_running() is False
        assert _read_uninstall_version(Path("a.exe")) is None

    def test_registry_helpers_without_winreg(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(metashape_launcher, "winreg", None)
        assert metashape_launcher._read_registry_install_dir("HKLM", "cle") is None
        assert _read_uninstall_version(Path("a.exe")) is None
        assert _reg_query_str(object(), "nom") == ""

    def test_parse_display_icon_path(self) -> None:
        assert (
            _parse_display_icon_path(r'"C:\Program Files\Agisoft\metashape.exe",0')
            == r"C:\Program Files\Agisoft\metashape.exe"
        )
        assert (
            _parse_display_icon_path(r"\\server\share\metashape.exe,-1")
            == r"\\server\share\metashape.exe"
        )
        assert _parse_display_icon_path("relative/metashape.exe") is None
        assert _parse_display_icon_path("") is None

    def test_read_uninstall_version_with_fake_winreg(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exe_pro = write_exe(tmp_path / "Agisoft" / "Metashape Pro" / "metashape.exe")
        fake_winreg = _FakeWinreg(
            {
                (
                    _FakeWinreg.HKEY_LOCAL_MACHINE,
                    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                    _FakeWinreg.KEY_READ | _FakeWinreg.KEY_WOW64_64KEY,
                ): {
                    "Old": {
                        "DisplayName": "Agisoft Metashape Professional",
                        "DisplayVersion": "2.1.2",
                        "Publisher": "Agisoft",
                        "InstallLocation": str(exe_pro.parent),
                    },
                    "NewByIcon": {
                        "DisplayName": "Agisoft Metashape Professional",
                        "DisplayVersion": "2.2.1",
                        "Publisher": "Agisoft LLC",
                        "DisplayIcon": f'"{exe_pro}",0',
                    },
                    "ThirdParty": {
                        "DisplayName": "Metashape Helper",
                        "DisplayVersion": "9.9.9",
                        "Publisher": "OtherVendor",
                        "InstallLocation": str(exe_pro.parent),
                    },
                }
            }
        )
        monkeypatch.setattr(metashape_launcher, "winreg", fake_winreg)
        monkeypatch.setattr(metashape_launcher.sys, "platform", "win32")
        monkeypatch.setattr(metashape_launcher, "read_registry_install_dir", lambda *_a: None)
        monkeypatch.setattr(metashape_launcher, "_STANDARD_PATHS", ())
        assert _read_uninstall_version(exe_pro) == "2.2.1"

        # Repli sans InstallLocation via correspondance d'édition sur chemin standard.
        fake_unlocated = _FakeWinreg(
            {
                (
                    _FakeWinreg.HKEY_LOCAL_MACHINE,
                    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                    _FakeWinreg.KEY_READ | _FakeWinreg.KEY_WOW64_64KEY,
                ): {
                    "StdEntry": {
                        "DisplayName": "Agisoft Metashape Standard",
                        "DisplayVersion": "1.9.0",
                        "Publisher": "Agisoft",
                    },
                    "ProEntry": {
                        "DisplayName": "Agisoft Metashape Pro",
                        "DisplayVersion": "2.2.0",
                        "Publisher": "Agisoft",
                    },
                }
            }
        )
        monkeypatch.setattr(metashape_launcher, "winreg", fake_unlocated)
        monkeypatch.setattr(metashape_launcher, "_STANDARD_PATHS", (str(exe_pro),))
        assert _read_uninstall_version(exe_pro) == "2.2.0"

    def test_is_metashape_running_windows_tasklist(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(metashape_launcher.sys, "platform", "win32")
        monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
        system_root = tmp_path / "Windows"
        monkeypatch.setenv("SystemRoot", str(system_root))
        commands: list[list[str]] = []

        def run_ok(command, **_kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(
                command, 0, stdout="Metashape.EXE  1234", stderr=""
            )

        monkeypatch.setattr(metashape_launcher.subprocess, "run", run_ok)
        assert _is_metashape_running() is True
        assert commands[0][0] == str(system_root / "System32" / "tasklist.exe")

        monkeypatch.setattr(
            metashape_launcher.subprocess,
            "run",
            lambda *_a, **_kw: subprocess.CompletedProcess(
                [], 0, stdout="INFO: aucune tâche", stderr=""
            ),
        )
        assert _is_metashape_running() is False

        def _raise_timeout(*_a: Any, **_kw: Any) -> Any:
            raise subprocess.TimeoutExpired("tasklist", 15)

        monkeypatch.setattr(metashape_launcher.subprocess, "run", _raise_timeout)
        assert _is_metashape_running() is None

        monkeypatch.setattr(
            metashape_launcher.subprocess,
            "run",
            lambda *_a, **_kw: subprocess.CompletedProcess(
                [], 1, stdout="", stderr="erreur tasklist"
            ),
        )
        assert _is_metashape_running() is None

        monkeypatch.delenv("SystemRoot")
        assert _is_metashape_running() is None


class TestCollectCandidates:
    def test_explicit_config_and_environment_are_deduped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exe = write_exe(tmp_path / "metashape.exe")
        _isolate_env(monkeypatch)
        monkeypatch.setenv("METASHAPE_PATH", str(exe))
        config = {"metashape": {"executable_path": str(exe)}}

        candidates = _collect_candidates(config)

        assert candidates == [(exe, "config")]

    def test_environment_is_added_when_config_absent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exe = write_exe(tmp_path / "metashape.exe")
        _isolate_env(monkeypatch)
        monkeypatch.setenv("METASHAPE_PATH", str(tmp_path))

        assert _collect_candidates({}) == [(exe, "environment")]

    def test_registry_and_standard_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        registry_exe = write_exe(tmp_path / "registry" / "metashape.exe")
        standard_exe = write_exe(tmp_path / "standard" / "metashape.exe")
        monkeypatch.delenv("METASHAPE_PATH", raising=False)
        monkeypatch.setattr(
            metashape_launcher,
            "read_registry_install_dir",
            lambda hive, key: ".."
            if hive == "HKEY_CURRENT_USER"
            else f'"{registry_exe.parent}"',
        )
        monkeypatch.setattr(
            metashape_launcher, "_STANDARD_PATHS", (str(standard_exe),)
        )

        candidates = _collect_candidates({})

        assert candidates[0] == (
            registry_exe,
            "registry:SOFTWARE\\Agisoft\\Metashape Pro",
        )
        assert candidates[-1] == (standard_exe, "standard")
        paths = [path for path, _source in candidates]
        assert len(paths) == len(set(paths))

    def test_missing_explicit_path_logs_and_is_skipped(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _isolate_env(monkeypatch)
        config = {"metashape": {"executable_path": str(tmp_path / "absent.exe")}}

        with caplog.at_level("WARNING"):
            assert _collect_candidates(config) == []
        assert "ne pointe vers aucun exécutable" in caplog.text

    def test_include_explicit_false_skips_config_and_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exe = write_exe(tmp_path / "metashape.exe")
        _isolate_env(monkeypatch)
        monkeypatch.setenv("METASHAPE_PATH", str(exe))
        config = {"metashape": {"executable_path": str(exe)}}

        assert _collect_candidates(config, include_explicit=False) == []


class TestDetectInstallation:
    def test_no_installation_returns_none(
        self, monkeypatch: pytest.MonkeyPatch, frozen_cfg: Mapping[str, Any]
    ) -> None:
        _isolate_env(monkeypatch)
        assert detect_installation(frozen_cfg) is None
        assert detect_metashape(frozen_cfg) is None
        with pytest.raises(MetashapeNotFoundError, match="Metashape introuvable"):
            find_metashape_executable(frozen_cfg)

    def test_explicit_config_wins_even_for_older_version(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        old_exe = write_exe(tmp_path / "old" / "metashape.exe")
        new_exe = write_exe(tmp_path / "new" / "metashape.exe")
        _isolate_env(monkeypatch)
        monkeypatch.setattr(metashape_launcher, "_STANDARD_PATHS", (str(new_exe),))
        versions = {old_exe: "1.8.5", new_exe: "2.2.1"}
        monkeypatch.setattr(
            metashape_launcher, "metashape_version", lambda path: versions.get(path)
        )
        monkeypatch.setattr(
            metashape_launcher,
            "metashape_product_name",
            lambda path: "Agisoft Metashape Professional",
        )
        config = {"metashape": {"executable_path": str(old_exe)}}

        result = detect_installation(config)

        assert result is not None
        assert result.executable == old_exe
        assert result.source == "config"
        assert result.version == "1.8.5"
        assert result.edition is MetashapeEdition.PRO
        assert find_metashape_executable(config) == old_exe
        assert detect_metashape(config) == old_exe

    def test_missing_config_falls_back_to_environment(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        exe = write_exe(tmp_path / "metashape.exe")
        _isolate_env(monkeypatch)
        monkeypatch.setenv("METASHAPE_PATH", str(exe))
        monkeypatch.setattr(
            metashape_launcher, "metashape_version", lambda path: "2.2"
        )
        monkeypatch.setattr(
            metashape_launcher, "metashape_product_name", lambda path: None
        )
        config = {"metashape": {"executable_path": str(tmp_path / "absent.exe")}}

        with caplog.at_level("WARNING"):
            result = detect_installation(config)

        assert result is not None
        assert result.executable == exe
        assert result.source == "environment"
        assert "ne pointe vers aucun exécutable" in caplog.text

    def test_newest_detected_version_wins(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        old = write_exe(tmp_path / "old" / "metashape.exe")
        new = write_exe(tmp_path / "new" / "metashape.exe")
        versions = {old: "1.8.5", new: "2.2.1"}
        _isolate_env(monkeypatch)
        monkeypatch.setattr(metashape_launcher, "_STANDARD_PATHS", (str(old), str(new)))
        monkeypatch.setattr(
            metashape_launcher, "metashape_version", lambda path: versions[path]
        )
        monkeypatch.setattr(
            metashape_launcher, "metashape_product_name", lambda path: None
        )

        result = detect_installation({})

        assert result is not None
        assert result.executable == new
        assert result.version == "2.2.1"

    def test_first_candidate_kept_when_no_version_is_detected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = write_exe(tmp_path / "a" / "metashape.exe")
        second = write_exe(tmp_path / "b" / "metashape.exe")
        _isolate_env(monkeypatch)
        monkeypatch.setattr(
            metashape_launcher, "_STANDARD_PATHS", (str(first), str(second))
        )
        monkeypatch.setattr(metashape_launcher, "metashape_version", lambda path: None)
        monkeypatch.setattr(
            metashape_launcher, "metashape_product_name", lambda path: None
        )

        result = detect_installation({})

        assert result is not None
        assert result.executable == first

    def test_installation_context_resolves_provenance_from_config_and_registry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exe_cfg = write_exe(tmp_path / "cfg" / "metashape.exe")
        exe_reg = write_exe(tmp_path / "reg" / "metashape.exe")
        _isolate_env(monkeypatch)
        monkeypatch.setattr(metashape_launcher, "metashape_version", lambda _p: "2.2.1")
        monkeypatch.setattr(metashape_launcher, "metashape_product_name", lambda _p: None)
        monkeypatch.setattr(
            metashape_launcher,
            "read_registry_install_dir",
            lambda h, k: str(exe_reg.parent)
            if h == "HKEY_LOCAL_MACHINE" and "WOW6432Node" not in k and k.endswith("Pro")
            else None,
        )

        ctx_cfg = _installation_context(
            exe_cfg, {"metashape": {"executable_path": str(exe_cfg)}}
        )
        assert ctx_cfg.executable == exe_cfg
        assert ctx_cfg.source == "config"
        assert ctx_cfg.edition is MetashapeEdition.UNKNOWN

        ctx_reg = _installation_context(exe_reg, {})
        assert ctx_reg.executable == exe_reg
        assert ctx_reg.source == r"registry:SOFTWARE\Agisoft\Metashape Pro"
        assert ctx_reg.edition is MetashapeEdition.PRO

    def test_installation_context_falls_back_to_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exe = write_exe(tmp_path / "Metashape" / "metashape.exe")
        _isolate_env(monkeypatch)
        monkeypatch.setattr(metashape_launcher, "metashape_version", lambda path: "2.2.1")
        monkeypatch.setattr(
            metashape_launcher, "metashape_product_name", lambda path: None
        )

        result = _installation_context(exe, {})

        assert result.executable == exe
        assert result.source == ""
        assert result.edition is MetashapeEdition.STANDARD
