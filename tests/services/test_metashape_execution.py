"""Tests Metashape — exécution headless, import, création/ouverture et suivi.

Distinction API publique / helpers internes :
- API publique : ``create_and_open``, ``open_existing``, ``is_project_open``,
  ``write_import_artifacts`` et les fabriques ``tests.factories`` ;
- helpers internes : exécution headless et processus (``_run_headless``,
  ``_execute_headless``, ``_run_real_popen_with_timeout``), journal et
  nettoyage (``_append_import_log``, ``_safe_append_import_log``,
  ``_cleanup_import_artifacts``, ``_cleanup_created_artifacts``), identité et
  suivi (``_path_identity``, ``_is_unmocked_real_popen``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from config.defaults import default_config
from services import metashape_launcher
from services.dataset_preparer import MAPPING_FILENAME
from services.metashape_launcher import (
    IMAGES_LIST_NAME,
    IMPORT_LOG_NAME,
    IMPORT_SCRIPT_NAME,
    MetashapeEdition,
    _append_import_log,
    _cleanup_created_artifacts,
    _cleanup_import_artifacts,
    _execute_headless,
    _is_unmocked_real_popen,
    _path_identity,
    _run_headless,
    _run_real_popen_with_timeout,
    _safe_append_import_log,
    create_and_open,
    is_project_open,
    open_existing,
    write_import_artifacts,
)
from tests.factories import (
    make_import_artifacts,
    make_metashape_installation,
    make_metashape_result,
)

# reset_launched_registry est une fixture autouse : importée pour être découverte par pytest.
from tests.services.metashape_helpers import (
    FakeProcess,
    TrackedProcess,
    installation,
    mapping_row,
    mark_reparse_point,
    reset_launched_registry,  # noqa: F401
    write_mapping,
)


class TestRunHeadless:
    def test_success_command_and_cwd_windows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        process = FakeProcess(output="Projet créé : 3 photos\n")
        captured: dict[str, Any] = {}

        monkeypatch.setattr(metashape_launcher.sys, "platform", "win32")
        monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
        monkeypatch.setattr(
            metashape_launcher.subprocess,
            "Popen",
            lambda command, **kwargs: (
                captured.update(command=command, kwargs=kwargs),
                process,
            )[1],
        )
        executable = tmp_path / "metashape.exe"
        script = tmp_path / "script.py"

        success, output = _run_headless(executable, script, 30, cwd=tmp_path)

        assert success is True
        assert output == "Projet créé : 3 photos"
        assert captured["command"] == [str(executable), "-r", str(script)]
        assert captured["kwargs"]["cwd"] == str(tmp_path)
        assert captured["kwargs"]["stderr"] is subprocess.STDOUT
        assert captured["kwargs"]["creationflags"] == 0x08000000

    def test_linux_adds_offscreen(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        process = FakeProcess()
        captured: dict[str, Any] = {}
        monkeypatch.setattr(
            metashape_launcher.subprocess,
            "Popen",
            lambda command, **kwargs: captured.update(command=command) or process,
        )
        monkeypatch.setattr(metashape_launcher.sys, "platform", "linux")

        _run_headless(tmp_path / "metashape.exe", tmp_path / "s.py", 30)

        assert captured["command"][-2:] == ["-platform", "offscreen"]

    def test_launch_oserror(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def failing(command, **kwargs):
            raise OSError("introuvable")

        monkeypatch.setattr(metashape_launcher.subprocess, "Popen", failing)
        success, output = _run_headless(
            tmp_path / "metashape.exe", tmp_path / "s.py", 30
        )
        assert success is False
        assert "impossible de lancer Metashape" in output

    def test_popen_environment_forces_utf8_without_mutating_parent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        process = FakeProcess(output="ok", returncode=0)
        captured: dict[str, Any] = {}

        def fake_popen(command, **kwargs):
            captured.update(kwargs)
            return process

        monkeypatch.setattr(metashape_launcher.subprocess, "Popen", fake_popen)
        monkeypatch.delenv("PYTHONIOENCODING", raising=False)
        _execute_headless(tmp_path / "metashape.exe", tmp_path / "s.py", 30)

        assert captured["env"]["PYTHONIOENCODING"] == "utf-8"
        assert captured["env"] is not os.environ
        assert "PYTHONIOENCODING" not in os.environ

    def test_nonzero_return_code_truncates_short_but_keeps_full_and_marker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        body = "X" * 350
        marker = '__PDFA_IMPORT_SUMMARY__:{"imported": 0, "requested": 2}'
        monkeypatch.setattr(
            metashape_launcher.subprocess,
            "Popen",
            lambda command, **kwargs: FakeProcess(
                output=f"{body}\n{marker}\n", returncode=2
            ),
        )
        success, short, full = _execute_headless(
            tmp_path / "metashape.exe", tmp_path / "s.py", 30
        )
        assert success is False
        assert marker in short and marker in full
        assert len(short.splitlines()[0]) < len(full.splitlines()[0])

    def test_timeout_terminates_process(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        process = FakeProcess(timeout_first=True, poll=None, output="partiel")
        monkeypatch.setattr(
            metashape_launcher.subprocess,
            "Popen",
            lambda command, **kwargs: process,
        )
        success, short, full = _execute_headless(
            tmp_path / "metashape.exe", tmp_path / "s.py", 42
        )
        assert success is False
        assert short == "timeout : la création du projet a dépassé 42 s"
        assert "partiel" in full
        assert process.terminated == 1
        assert process.killed == 0

    def test_timeout_kills_when_terminate_hangs_and_closes_undrainable_stdout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        process = FakeProcess(
            timeout_first=True,
            poll=None,
            wait_timeouts=2,
            timeout_output=b"bytes_partiel",
        )
        calls = {"count": 0}

        def communicate(timeout=None):
            calls["count"] += 1
            raise subprocess.TimeoutExpired(
                cmd="x", timeout=timeout, output=b"bytes_partiel"
            )

        process.communicate = communicate  # type: ignore[method-assign]
        monkeypatch.setattr(
            metashape_launcher.subprocess,
            "Popen",
            lambda command, **kwargs: process,
        )
        success, _short, full = _execute_headless(
            tmp_path / "metashape.exe", tmp_path / "s.py", 30
        )
        assert success is False
        assert process.terminated == 1
        assert process.killed == 1
        assert process.stdout.closed is True
        assert "bytes_partiel" in full

    def test_execute_headless_reports_surviving_process_and_closes_stdout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        process = FakeProcess(
            timeout_first=True,
            poll=None,
            wait_timeouts=2,
            timeout_output=b"partiel",
        )

        def failing_communicate(timeout: Any = None) -> Any:
            raise subprocess.TimeoutExpired(cmd="x", timeout=timeout, output=b"partiel")

        monkeypatch.setattr(process, "communicate", failing_communicate)
        monkeypatch.setattr(
            metashape_launcher.subprocess,
            "Popen",
            lambda command, **kwargs: process,
        )
        states: list[bool] = []

        success, _short, _full = _execute_headless(
            tmp_path / "metashape.exe",
            tmp_path / "s.py",
            30,
            process_stopped=states.append,
        )

        assert success is False
        assert states[-1] is False
        assert process.killed == 1
        assert process.stdout.closed is True

    def test_fake_timeout_with_finished_process_is_success(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        process = FakeProcess(
            timeout_first=True, poll=0, output="terminé", returncode=0
        )
        monkeypatch.setattr(
            metashape_launcher.subprocess,
            "Popen",
            lambda command, **kwargs: process,
        )
        success, output = _run_headless(
            tmp_path / "metashape.exe", tmp_path / "s.py", 30
        )
        assert success is True
        assert output == "terminé"
        assert process.communicate_calls == 2

    def test_fake_timeout_with_undrainable_output_closes_stdout_safely(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        process = FakeProcess(timeout_first=True, poll=0, returncode=0)
        calls = {"count": 0}

        def communicate(timeout=None):
            calls["count"] += 1
            raise subprocess.TimeoutExpired(cmd="x", timeout=timeout, output="partiel")

        process.communicate = communicate  # type: ignore[method-assign]
        monkeypatch.setattr(
            metashape_launcher.subprocess,
            "Popen",
            lambda command, **kwargs: process,
        )
        success, output = _run_headless(
            tmp_path / "metashape.exe", tmp_path / "s.py", 30
        )
        assert success is True
        assert output == "partiel"
        assert calls["count"] == 2
        assert process.stdout.closed is True

    def test_real_popen_with_timeout_success_and_timeout(self, tmp_path: Path) -> None:
        """Vérifie le chemin ``subprocess.Popen`` réel non monkeypatché."""
        proc_ok = subprocess.Popen(
            [sys.executable, "-c", "print('bonjour_metashape')"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert _is_unmocked_real_popen(proc_ok) is True
        ok, short, full = _run_real_popen_with_timeout(proc_ok, 5.0)
        assert (ok, short, full) == (True, "bonjour_metashape", "bonjour_metashape")

        ready_file = tmp_path / "ready"
        proc_slow = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import pathlib, time; "
                    "print('debut', flush=True); "
                    f"pathlib.Path({str(ready_file)!r}).write_text('1'); "
                    "time.sleep(10)"
                ),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        deadline = time.monotonic() + 5.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        ok, short, full = _run_real_popen_with_timeout(proc_slow, 0.2)
        assert ok is False
        assert "timeout :" in short
        assert "debut" in full

        dummy_script = tmp_path / "s.py"
        dummy_script.write_text("", encoding="utf-8")
        ok, short, _full = _execute_headless(Path(sys.executable), dummy_script, 5.0)
        assert ok is False
        assert short.startswith("code retour ")


class TestImportLogAndCleanup:
    def test_append_import_log_appends_sections(self, tmp_path: Path) -> None:
        first = _append_import_log(tmp_path, default_config(), "première sortie")
        second = _append_import_log(tmp_path, default_config(), "deuxième sortie")

        assert first == second == tmp_path / "_prep" / IMPORT_LOG_NAME
        text = first.read_text(encoding="utf-8")
        assert text.count("=====") == 4
        assert "première sortie" in text
        assert "deuxième sortie" in text

    def test_append_import_log_rejects_reparse_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log_path = tmp_path / "_prep" / IMPORT_LOG_NAME
        log_path.parent.mkdir()
        log_path.write_bytes(b"original")
        mark_reparse_point(monkeypatch, log_path)

        with pytest.raises(ValueError, match="reparse point"):
            _append_import_log(tmp_path, default_config(), "nouvelle sortie")

        assert log_path.read_bytes() == b"original"

    def test_safe_append_import_log_handles_oserror(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(
            metashape_launcher,
            "_append_import_log",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError("lecture seule")),
        )
        with caplog.at_level("WARNING"):
            assert _safe_append_import_log(tmp_path, default_config(), "log") is None
        assert "Impossible d'écrire le journal d'import" in caplog.text

    def test_cleanup_import_artifacts_removes_transient_files(
        self, tmp_path: Path
    ) -> None:
        artifacts = write_import_artifacts(
            tmp_path, default_config(), tmp_path / "Trip.psx"
        )
        assert artifacts.images_path.exists()
        assert artifacts.script_path.exists()

        _cleanup_import_artifacts(artifacts)

        assert not artifacts.images_path.exists()
        assert not artifacts.script_path.exists()
        _cleanup_import_artifacts(artifacts)

    def test_cleanup_import_artifacts_preserves_substituted_file(
        self, tmp_path: Path
    ) -> None:
        artifacts = write_import_artifacts(
            tmp_path, default_config(), tmp_path / "Trip.psx"
        )
        artifacts.images_path.unlink()
        artifacts.images_path.write_text("remplacé", encoding="utf-8")

        _cleanup_import_artifacts(artifacts)

        assert artifacts.images_path.read_text(encoding="utf-8") == "remplacé"
        assert not artifacts.script_path.exists()

    def test_cleanup_import_artifacts_error_is_logged(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        artifacts = write_import_artifacts(
            tmp_path, default_config(), tmp_path / "Trip.psx"
        )

        def failing(self):
            raise OSError("verrouillé")

        monkeypatch.setattr(Path, "unlink", failing)
        with caplog.at_level("WARNING"):
            _cleanup_import_artifacts(artifacts)

        assert "Suppression impossible" in caplog.text

    def test_cleanup_removes_psx_and_files_directory(self, tmp_path: Path) -> None:
        psx = tmp_path / "Trip.psx"
        psx.write_text("projet", encoding="utf-8")
        files = tmp_path / "Trip.files"
        files.mkdir()
        (files / "chunk.zip").write_text("x", encoding="utf-8")

        _cleanup_created_artifacts(psx)

        assert not psx.exists()
        assert not files.exists()

    def test_cleanup_preserves_substituted_and_new_artifacts(self, tmp_path: Path) -> None:
        psx = tmp_path / "Trip.psx"
        psx.write_bytes(b"run")
        owned = {psx: _path_identity(psx)}
        psx.write_bytes(b"foreign")

        _cleanup_created_artifacts(psx, owned_identities=owned)

        assert psx.read_bytes() == b"foreign"

        new_psx = tmp_path / "New.psx"
        new_psx.write_bytes(b"foreign new")
        _cleanup_created_artifacts(new_psx, owned_identities={new_psx: None})
        assert new_psx.read_bytes() == b"foreign new"

    def test_cleanup_preserves_explicitly_preexisting_psx(self, tmp_path: Path) -> None:
        psx = tmp_path / "Trip.psx"
        psx.write_bytes(b"preexisting")

        _cleanup_created_artifacts(psx, psx_preexisted=True)

        assert psx.read_bytes() == b"preexisting"

    def test_cleanup_preserves_preexisting_files_dir_and_confines_to_source(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        source = tmp_path / "source"
        outside = tmp_path / "outside"
        source.mkdir()
        outside.mkdir()

        psx = source / "Trip.psx"
        files = source / "Trip.files"
        psx.write_text("projet", encoding="utf-8")
        files.mkdir()
        (files / "keep.txt").write_text("x", encoding="utf-8")

        _cleanup_created_artifacts(psx, keep_files_dir=True, source=source)
        assert not psx.exists()
        assert files.is_dir() and (files / "keep.txt").is_file()

        outside_psx = outside / "evil.psx"
        outside_psx.write_text("keep", encoding="utf-8")
        with caplog.at_level("ERROR"):
            _cleanup_created_artifacts(outside_psx, source=source)
        assert outside_psx.exists()
        assert "Nettoyage refusé hors du dossier source" in caplog.text

    def test_cleanup_missing_artifacts_is_silent(self, tmp_path: Path) -> None:
        _cleanup_created_artifacts(tmp_path / "absent.psx")

    def test_cleanup_error_is_logged_not_raised(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        psx = tmp_path / "Trip.psx"
        psx.write_text("projet", encoding="utf-8")

        def failing(self):
            raise OSError("verrouillé")

        monkeypatch.setattr(Path, "unlink", failing)
        with caplog.at_level("ERROR"):
            _cleanup_created_artifacts(psx)
        assert "Nettoyage impossible" in caplog.text


class TestCreateAndOpen:
    def prepare(self, tmp_path: Path) -> tuple[Path, Path]:
        source = tmp_path / "dataset"
        source.mkdir()
        (source / "a.jpg").write_bytes(b"photo")
        write_mapping(source, [mapping_row("a.jpg")])
        executable = tmp_path / "metashape.exe"
        executable.write_bytes(b"MZ")
        return source, executable

    def patch_installation(
        self,
        monkeypatch: pytest.MonkeyPatch,
        executable: Path,
        *,
        edition: MetashapeEdition = MetashapeEdition.PRO,
        version: str | None = "2.2.1",
        running: bool = False,
    ) -> None:
        monkeypatch.setattr(
            metashape_launcher,
            "_installation_context",
            lambda exe, config: installation(exe, version=version, edition=edition),
        )
        monkeypatch.setattr(
            metashape_launcher, "is_metashape_running", lambda: running
        )

    @staticmethod
    def summary_line(**payload) -> str:
        return "__PDFA_IMPORT_SUMMARY__:" + json.dumps(payload, ensure_ascii=False)

    def test_invalid_dataset_name_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(monkeypatch, executable)

        result = create_and_open(source, default_config(), executable, "CON")
        assert result.success is False
        assert result.psx_path is None

    def test_existing_project_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        (source / "Trip.psx").write_text("existant", encoding="utf-8")
        self.patch_installation(monkeypatch, executable)

        result = create_and_open(source, default_config(), executable, "Trip")

        assert result.success is False
        assert "Un projet existe déjà" in result.message
        assert result.psx_path == source / "Trip.psx"

    def test_orphan_files_dir_is_refused_and_preserved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(monkeypatch, executable)
        files_dir = source / "Trip.files"
        files_dir.mkdir()
        (files_dir / "keep.bin").write_bytes(b"keep")

        result = create_and_open(source, default_config(), executable, "Trip")

        assert result.success is False
        assert "Renommez" in result.message
        assert "déplacez" in result.message
        assert "autre nom" in result.message
        assert (files_dir / "keep.bin").read_bytes() == b"keep"
        assert not (source / "_prep" / IMPORT_SCRIPT_NAME).exists()

    def test_running_instance_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(monkeypatch, executable, running=True)

        result = create_and_open(source, default_config(), executable, "Trip")

        assert result.success is False
        assert "instance de Metashape" in result.message

    def test_process_check_failure_is_refused_before_writing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(monkeypatch, executable)
        monkeypatch.setattr(metashape_launcher, "is_metashape_running", lambda: None)

        result = create_and_open(source, default_config(), executable, "Trip")

        assert result.success is False
        assert "Impossible de vérifier" in result.message
        assert "aucune instance Metashape" in result.message
        assert not (source / "_prep" / IMPORT_SCRIPT_NAME).exists()

    def test_standard_edition_is_refused_before_writing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(
            monkeypatch, executable, edition=MetashapeEdition.STANDARD
        )

        result = create_and_open(source, default_config(), executable, "Trip")

        assert result.success is False
        assert "édition Standard" in result.message
        assert not (source / "_prep" / IMPORT_SCRIPT_NAME).exists()

    def test_no_images_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = tmp_path / "dataset"
        source.mkdir()
        executable = tmp_path / "metashape.exe"
        executable.write_bytes(b"MZ")
        self.patch_installation(monkeypatch, executable)
        labels: list[str] = []

        result = create_and_open(
            source, default_config(), executable, "Trip", progress=labels.append
        )

        assert result.success is False
        assert "Aucune photographie conservée" in result.message
        assert labels == ["Création du projet…"]

    def test_corrupt_mapping_returns_failure_without_writing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        (source / "_prep" / MAPPING_FILENAME).write_text(
            "a,b\n1,2\n", encoding="utf-8"
        )
        self.patch_installation(monkeypatch, executable)
        monkeypatch.setattr(
            metashape_launcher,
            "_run_headless",
            lambda *_a, **_kw: pytest.fail("Metashape headless ne doit pas être lancé"),
        )
        labels: list[str] = []

        result = create_and_open(
            source, default_config(), executable, "Trip", progress=labels.append
        )

        assert result.success is False
        assert result.psx_path == source / "Trip.psx"
        assert "illisible" in result.message.lower()
        assert labels == ["Création du projet…"]
        assert not (source / "Trip.psx").exists()
        assert not (source / "_prep" / IMPORT_SCRIPT_NAME).exists()
        assert not (source / "_prep" / IMAGES_LIST_NAME).exists()

    def test_write_artifacts_oserror_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(monkeypatch, executable)
        monkeypatch.setattr(
            metashape_launcher,
            "write_import_artifacts",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disque plein")),
        )

        result = create_and_open(source, default_config(), executable, "Trip")
        assert result.success is False
        assert "Impossible d'écrire les fichiers d'import" in result.message

    def test_surviving_headless_process_preserves_artifacts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(monkeypatch, executable)
        psx_path = source / "Trip.psx"
        cleanup_calls: list[Path] = []

        def fake_execute(exe, script, timeout, cwd=None, process_stopped=None):
            del exe, script, timeout, cwd
            psx_path.write_bytes(b"created during run")
            if process_stopped is not None:
                process_stopped(False)
            return False, "échec", "échec"

        monkeypatch.setattr(metashape_launcher, "_execute_headless", fake_execute)
        monkeypatch.setattr(
            metashape_launcher,
            "_cleanup_created_artifacts",
            lambda path, **_kwargs: cleanup_calls.append(path),
        )
        result = create_and_open(source, default_config(), executable, "Trip")

        assert result.success is False
        assert cleanup_calls == []
        assert psx_path.read_bytes() == b"created during run"
        assert "processus encore actif" in result.message

    def test_success_creates_artifacts_log_and_opens_with_frozen_cfg(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        frozen_cfg: Mapping[str, Any],
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(monkeypatch, executable)
        calls: list[list[str]] = []
        headless_calls: list[tuple[Any, ...]] = []

        def fake_headless(exe, script, timeout, cwd=None):
            headless_calls.append((exe, script, timeout, cwd))
            (source / "Trip.psx").write_text("projet", encoding="utf-8")
            return True, "Projet créé : 1 photos"

        monkeypatch.setattr(metashape_launcher, "_run_headless", fake_headless)

        def fake_popen(command, **_kwargs):
            calls.append(command)
            return FakeProcess()

        monkeypatch.setattr(metashape_launcher.subprocess, "Popen", fake_popen)
        labels: list[str] = []

        result = create_and_open(
            source, frozen_cfg, executable, "Trip", progress=labels.append
        )

        assert result.success is True
        assert "Projet créé et ouvert" in result.message
        assert result.psx_path == source / "Trip.psx"
        assert headless_calls and headless_calls[0][2] == 600
        assert headless_calls[0][3] == source
        assert calls == [[str(executable), str(source / "Trip.psx")]]
        assert labels == [
            "Création du projet…",
            "Import de 1 photographies…",
            "Ouverture de Metashape…",
        ]
        assert is_project_open(source / "Trip.psx") is True
        log = (source / "_prep" / IMPORT_LOG_NAME).read_text(encoding="utf-8")
        assert "metashape.exe -r metashape_import.py" in log

    def test_default_execute_headless_branch_without_run_headless_patch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(monkeypatch, executable)

        def fake_popen(cmd: list[str], **_kw: Any) -> FakeProcess:
            if "-r" in cmd:
                (source / "Trip.psx").write_text("projet", encoding="utf-8")
                return FakeProcess(returncode=0, output="Import terminé")
            return FakeProcess(returncode=None)

        monkeypatch.setattr(metashape_launcher.subprocess, "Popen", fake_popen)

        result = create_and_open(source, default_config(), executable, "Trip")
        assert result.success is True
        assert result.has_warnings is False
        assert result.imported_count is None
        assert not (source / "_prep" / IMAGES_LIST_NAME).exists()

    def test_success_summary_cleans_transient_artifacts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(monkeypatch, executable)

        def fake_headless(exe, script, timeout, cwd=None):
            (source / "Trip.psx").write_text("projet", encoding="utf-8")
            return True, (
                "Projet créé : 1 photos\n"
                + self.summary_line(imported=1, requested=1)
            )

        monkeypatch.setattr(metashape_launcher, "_run_headless", fake_headless)
        monkeypatch.setattr(
            metashape_launcher.subprocess, "Popen", lambda command, **kwargs: None
        )

        result = create_and_open(source, default_config(), executable, "Trip")

        assert result.success is True
        assert result.imported_count == 1
        assert result.requested_count == 1
        assert result.has_warnings is False
        assert not (source / "_prep" / IMAGES_LIST_NAME).exists()
        assert not (source / "_prep" / IMPORT_SCRIPT_NAME).exists()

    def test_partial_import_reports_warnings_truncates_and_keeps_artifacts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        ignored_names = [f"bad_{i:02d}.cr2" for i in range(1, 13)]
        rows = [mapping_row("a.jpg")]
        for name in ignored_names:
            (source / name).write_bytes(b"raw")
            rows.append(mapping_row(name))
        write_mapping(source, rows)
        self.patch_installation(monkeypatch, executable)

        def fake_headless(exe, script, timeout, cwd=None):
            (source / "Trip.psx").write_text("projet", encoding="utf-8")
            return True, (
                "Projet créé : 1 photos\n"
                + self.summary_line(
                    imported=1,
                    requested=13,
                    ignored_counts_by_ext={".cr2": 12},
                    ignored_files=ignored_names,
                    errors_by_ext={".cr2": "unsupported"},
                )
            )

        monkeypatch.setattr(metashape_launcher, "_run_headless", fake_headless)
        monkeypatch.setattr(
            metashape_launcher.subprocess, "Popen", lambda command, **kwargs: None
        )

        result = create_and_open(source, default_config(), executable, "Trip")

        assert result.success is True
        assert result.has_warnings is True
        assert result.imported_count == 1
        assert result.requested_count == 13
        assert result.ignored_files == tuple(ignored_names)
        assert result.ignored_counts_by_ext == ((".cr2", 12),)
        assert result.errors_by_ext == ((".cr2", "unsupported"),)
        assert result.unsupported_formats == ".cr2 : 12 (unsupported)"
        assert "Projet créé avec avertissement" in result.message
        assert "1/13" in result.message
        assert "Formats ignorés : .cr2 : 12 (unsupported)" in result.message
        assert "bad_10.cr2 … et 2 autre(s)" in result.message
        assert "Détails consignés dans :" in result.message
        assert (source / "_prep" / IMAGES_LIST_NAME).exists()
        assert (source / "_prep" / IMPORT_SCRIPT_NAME).exists()

    def test_zero_imported_is_a_failure_and_keeps_artifacts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(monkeypatch, executable)

        def fake_headless(exe, script, timeout, cwd=None):
            (source / "Trip.psx").write_text("partiel", encoding="utf-8")
            return True, self.summary_line(
                imported=0,
                requested=1,
                ignored_counts_by_ext={".jpg": 1},
                errors_by_ext={".jpg": "refusé"},
            )

        monkeypatch.setattr(metashape_launcher, "_run_headless", fake_headless)
        monkeypatch.setattr(
            metashape_launcher.subprocess, "Popen", lambda command, **kwargs: None
        )

        result = create_and_open(source, default_config(), executable, "Trip")

        assert result.success is False
        assert result.imported_count == 0
        assert result.requested_count == 1
        assert "Aucune des 1 photographie(s)" in result.message
        assert "refusé" in result.message
        assert not (source / "Trip.psx").exists()
        assert (source / "_prep" / IMAGES_LIST_NAME).exists()
        assert (source / "_prep" / IMPORT_SCRIPT_NAME).exists()

    def test_headless_failure_preserves_uncertain_psx_and_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(monkeypatch, executable)

        pre_files = source / "Trip.files"

        def failing_headless(exe, script, timeout, cwd=None):
            pre_files.mkdir()
            (pre_files / "keep.bin").write_bytes(b"keep")
            (source / "Trip.psx").write_text("partiel", encoding="utf-8")
            return False, "E" * 500

        monkeypatch.setattr(metashape_launcher, "_run_headless", failing_headless)
        monkeypatch.setattr(
            metashape_launcher, "_safe_append_import_log", lambda *_a, **_kw: None
        )
        open_calls: list[Any] = []
        monkeypatch.setattr(
            metashape_launcher.subprocess,
            "Popen",
            lambda command, **kwargs: open_calls.append(command),
        )

        result = create_and_open(source, default_config(), executable, "Trip")

        assert result.success is False
        assert "Échec de la création du projet" in result.message
        assert "\n…\n" in result.message
        assert "Journal d'import indisponible" in result.message
        assert (source / "Trip.psx").read_text(encoding="utf-8") == "partiel"
        assert pre_files.is_dir() and (pre_files / "keep.bin").is_file()
        assert open_calls == []

    def test_success_without_psx_is_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(monkeypatch, executable)
        monkeypatch.setattr(
            metashape_launcher,
            "_run_headless",
            lambda exe, script, timeout, cwd=None: (True, "ok"),
        )
        monkeypatch.setattr(
            metashape_launcher.subprocess,
            "Popen",
            lambda command, **kwargs: None,
        )

        result = create_and_open(source, default_config(), executable, "Trip")

        assert result.success is False
        assert "Échec de la création du projet" in result.message

    def test_graphical_open_failure_and_already_open_variants(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(monkeypatch, executable)

        # 1. Échec ouverture GUI sur succès complet.
        monkeypatch.setattr(
            metashape_launcher,
            "_run_headless",
            lambda exe, script, timeout, cwd=None: (
                (source / "Trip.psx").write_text("projet", encoding="utf-8")
                or True,
                "ok",
            ),
        )

        def failing_open(command, **kwargs):
            raise OSError("pas d'affichage")

        monkeypatch.setattr(metashape_launcher.subprocess, "Popen", failing_open)
        result = create_and_open(source, default_config(), executable, "Trip")
        assert result.success is True
        assert result.has_warnings is False
        assert "l'ouverture graphique a échoué" in result.message
        assert is_project_open(source / "Trip.psx") is False

        # 2. Échec ouverture GUI sur import partiel.
        (source / "b.cr2").write_bytes(b"raw")
        write_mapping(source, [mapping_row("a.jpg"), mapping_row("b.cr2")])
        monkeypatch.setattr(
            metashape_launcher,
            "_run_headless",
            lambda exe, script, timeout, cwd=None: (
                (source / "Partiel.psx").write_text("projet", encoding="utf-8")
                or True,
                self.summary_line(
                    imported=1,
                    requested=2,
                    ignored_counts_by_ext={".cr2": 1},
                    ignored_files=["b.cr2"],
                ),
            ),
        )
        res_partial_err = create_and_open(source, default_config(), executable, "Partiel")
        assert res_partial_err.success is True
        assert res_partial_err.has_warnings is True
        assert "l'ouverture graphique a échoué" in res_partial_err.message
        assert "Détails consignés dans :" in res_partial_err.message

        # 3. Projet déjà ouvert au moment du lancement GUI.
        monkeypatch.setattr(metashape_launcher, "_try_begin_launch", lambda _p: False)
        monkeypatch.setattr(
            metashape_launcher,
            "_run_headless",
            lambda exe, script, timeout, cwd=None: (
                (source / "DejaOuvert.psx").write_text("projet", encoding="utf-8")
                or True,
                self.summary_line(imported=2, requested=2),
            ),
        )
        res_open = create_and_open(source, default_config(), executable, "DejaOuvert")
        assert res_open.success is True
        assert "déjà ouvert sur ce projet" in res_open.message

    def test_unknown_edition_warns_but_proceeds(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(
            monkeypatch, executable, edition=MetashapeEdition.UNKNOWN
        )
        monkeypatch.setattr(
            metashape_launcher,
            "_run_headless",
            lambda exe, script, timeout, cwd=None: (
                (source / "Trip.psx").write_text("projet", encoding="utf-8")
                or True,
                "ok",
            ),
        )
        monkeypatch.setattr(
            metashape_launcher.subprocess, "Popen", lambda command, **kwargs: None
        )

        with caplog.at_level("WARNING"):
            result = create_and_open(source, default_config(), executable, "Trip")

        assert result.success is True
        assert "Édition de Metashape inconnue" in caplog.text

    def test_version_1x_warns_but_proceeds(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(monkeypatch, executable, version="1.8.5")
        monkeypatch.setattr(
            metashape_launcher,
            "_run_headless",
            lambda exe, script, timeout, cwd=None: (
                (source / "Trip.psx").write_text("projet", encoding="utf-8")
                or True,
                "ok",
            ),
        )
        monkeypatch.setattr(
            metashape_launcher.subprocess, "Popen", lambda command, **kwargs: None
        )

        with caplog.at_level("WARNING"):
            result = create_and_open(source, default_config(), executable, "Trip")

        assert result.success is True
        assert "API 2.x" in caplog.text

    def test_custom_timeout_is_used(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(monkeypatch, executable)
        config = default_config()
        config["metashape"]["headless_timeout_seconds"] = 12
        captured: list[float] = []

        def fake_headless(exe, script, timeout, cwd=None):
            captured.append(timeout)
            (source / "Trip.psx").write_text("projet", encoding="utf-8")
            return True, "ok"

        monkeypatch.setattr(metashape_launcher, "_run_headless", fake_headless)
        monkeypatch.setattr(
            metashape_launcher.subprocess, "Popen", lambda command, **kwargs: None
        )

        create_and_open(source, config, executable, "Trip")

        assert captured == [12.0]

    def test_discarded_destinations_are_logged(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        source, executable = self.prepare(tmp_path)
        write_mapping(
            source,
            [mapping_row("a.jpg"), mapping_row("absent.jpg")],
        )
        self.patch_installation(monkeypatch, executable)
        monkeypatch.setattr(
            metashape_launcher,
            "_run_headless",
            lambda exe, script, timeout, cwd=None: (
                (source / "Trip.psx").write_text("projet", encoding="utf-8")
                or True,
                "ok",
            ),
        )
        monkeypatch.setattr(
            metashape_launcher.subprocess, "Popen", lambda command, **kwargs: None
        )

        with caplog.at_level("WARNING"):
            create_and_open(source, default_config(), executable, "Trip")

        assert "destination(s) écartée(s)" in caplog.text

    def test_discarded_destinations_trigger_warning_and_requested_count(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        write_mapping(
            source,
            [mapping_row("a.jpg"), mapping_row("absent.jpg")],
        )
        self.patch_installation(monkeypatch, executable)

        def fake_headless(exe, script, timeout, cwd=None):
            (source / "Trip.psx").write_text("projet", encoding="utf-8")
            return True, self.summary_line(imported=1, requested=1)

        monkeypatch.setattr(metashape_launcher, "_run_headless", fake_headless)
        monkeypatch.setattr(
            metashape_launcher.subprocess, "Popen", lambda command, **kwargs: None
        )

        result = create_and_open(source, default_config(), executable, "Trip")

        assert result.success is True
        assert result.has_warnings is True
        assert result.imported_count == 1
        assert result.requested_count == 2
        assert "écartée" in result.message.lower()
        assert (source / "_prep" / IMAGES_LIST_NAME).exists()
        assert (source / "_prep" / IMPORT_SCRIPT_NAME).exists()

    def test_errors_by_ext_without_missing_marks_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(monkeypatch, executable)

        def fake_headless(exe, script, timeout, cwd=None):
            (source / "Trip.psx").write_text("projet", encoding="utf-8")
            return True, self.summary_line(
                imported=1,
                requested=1,
                errors_by_ext={".jpg": "boom"},
            )

        monkeypatch.setattr(metashape_launcher, "_run_headless", fake_headless)
        monkeypatch.setattr(
            metashape_launcher.subprocess, "Popen", lambda command, **kwargs: None
        )

        result = create_and_open(source, default_config(), executable, "Trip")

        assert result.success is True
        assert result.has_warnings is True
        assert "boom" in result.message
        assert "boom" in result.unsupported_formats
        assert result.ignored_counts_by_ext == ()
        assert result.errors_by_ext == ((".jpg", "boom"),)
        assert (source / "_prep" / IMAGES_LIST_NAME).exists()
        assert (source / "_prep" / IMPORT_SCRIPT_NAME).exists()

    def test_concurrent_calls_are_serialized_by_project_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, executable = self.prepare(tmp_path)
        self.patch_installation(monkeypatch, executable)
        entered = threading.Event()
        release = threading.Event()
        headless_calls = 0

        def slow_headless(*_a: Any, **_kw: Any) -> tuple[bool, str]:
            nonlocal headless_calls
            headless_calls += 1
            entered.set()
            release.wait(timeout=3.0)
            (source / "Concurrent.psx").write_text("projet", encoding="utf-8")
            return True, self.summary_line(imported=1, requested=1)

        monkeypatch.setattr(metashape_launcher, "_run_headless", slow_headless)
        monkeypatch.setattr(
            metashape_launcher.subprocess, "Popen", lambda *_a, **_kw: FakeProcess()
        )

        results: list[metashape_launcher.MetashapeResult] = []
        t1 = threading.Thread(
            target=lambda: results.append(
                create_and_open(source, default_config(), executable, "Concurrent")
            )
        )
        t2 = threading.Thread(
            target=lambda: results.append(
                create_and_open(source, default_config(), executable, "Concurrent")
            )
        )

        t1.start()
        assert entered.wait(timeout=2.0)
        t2.start()
        time.sleep(0.05)
        release.set()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)

        assert len(results) == 2
        assert headless_calls == 1
        assert sorted(r.success for r in results) == [False, True]
        refusal = next(r for r in results if not r.success)
        assert "Un projet existe déjà" in refusal.message


class TestOpenExisting:
    def test_missing_project(self, tmp_path: Path) -> None:
        result = open_existing(tmp_path / "absent.psx", tmp_path / "metashape.exe")
        assert result.success is False
        assert "n'existe pas" in result.message

    def test_success(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        psx = tmp_path / "Trip.psx"
        psx.write_text("projet", encoding="utf-8")
        calls: list[list[str]] = []
        monkeypatch.setattr(
            metashape_launcher.subprocess,
            "Popen",
            lambda command, **kwargs: calls.append(command),
        )

        result = open_existing(psx, tmp_path / "metashape.exe")

        assert result.success is True
        assert result.psx_path == psx
        assert calls == [[str(tmp_path / "metashape.exe"), str(psx)]]

    def test_launch_failure_clears_pending_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        psx = tmp_path / "Trip.psx"
        psx.write_text("projet", encoding="utf-8")

        def failing(command, **kwargs):
            raise OSError("introuvable")

        monkeypatch.setattr(metashape_launcher.subprocess, "Popen", failing)

        result = open_existing(psx, tmp_path / "metashape.exe")

        assert result.success is False
        assert "Impossible de lancer Metashape" in result.message
        assert is_project_open(psx) is False


class TestProjectTracking:
    def test_unknown_project_is_not_open(self, tmp_path: Path) -> None:
        assert is_project_open(tmp_path / "Trip.psx") is False

    def test_running_process_keeps_project_open(self, tmp_path: Path) -> None:
        psx = tmp_path / "Trip.psx"
        process = TrackedProcess(return_code=None)
        metashape_launcher._finish_launch(psx, process)  # type: ignore[arg-type]

        assert is_project_open(psx) is True
        assert process.poll_count == 1

    def test_finished_process_releases_project(self, tmp_path: Path) -> None:
        psx = tmp_path / "Trip.psx"
        process = TrackedProcess(return_code=0)
        metashape_launcher._finish_launch(psx, process)  # type: ignore[arg-type]

        assert is_project_open(psx) is False
        assert metashape_launcher._project_key(psx) not in metashape_launcher._LAUNCHED

    def test_pending_launch_marks_project_open_until_finished(
        self, tmp_path: Path
    ) -> None:
        psx = tmp_path / "Trip.psx"
        assert metashape_launcher._try_begin_launch(psx) is True
        assert is_project_open(psx) is True
        metashape_launcher._finish_launch(psx, None)
        assert is_project_open(psx) is False

    def test_key_is_case_insensitive_on_windows(self, tmp_path: Path) -> None:
        if os.name != "nt":
            pytest.skip("normalisation des chemins spécifique à Windows")
        psx = tmp_path / "Trip.psx"
        metashape_launcher._finish_launch(psx, TrackedProcess(return_code=None))  # type: ignore[arg-type]
        assert is_project_open(Path(str(psx).upper())) is True

    def test_open_existing_skips_launch_when_already_open(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        psx = tmp_path / "Trip.psx"
        psx.write_text("projet", encoding="utf-8")
        metashape_launcher._finish_launch(psx, TrackedProcess(return_code=None))  # type: ignore[arg-type]
        monkeypatch.setattr(
            metashape_launcher.subprocess,
            "Popen",
            lambda *args, **kwargs: pytest.fail("Metashape ne doit pas être relancé"),
        )

        result = open_existing(psx, tmp_path / "metashape.exe")

        assert result.success is True
        assert "déjà ouvert" in result.message

    def test_open_existing_registers_and_reopens_after_exit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        psx = tmp_path / "Trip.psx"
        psx.write_text("projet", encoding="utf-8")
        first = TrackedProcess(return_code=None)
        second = TrackedProcess(return_code=None)
        queue = [first, second]
        monkeypatch.setattr(
            metashape_launcher.subprocess, "Popen", lambda *args, **kwargs: queue.pop(0)
        )

        res1 = open_existing(psx, tmp_path / "metashape.exe")
        assert res1.success is True
        assert (
            metashape_launcher._LAUNCHED[metashape_launcher._project_key(psx)] is first
        )
        assert is_project_open(psx) is True

        first.return_code = 0
        assert is_project_open(psx) is False

        res2 = open_existing(psx, tmp_path / "metashape.exe")
        assert res2.success is True
        assert (
            metashape_launcher._LAUNCHED[metashape_launcher._project_key(psx)] is second
        )


class TestFactoriesSmoke:
    def test_metashape_factories(self) -> None:
        inst = make_metashape_installation(version="2.2.1")
        art = make_import_artifacts()
        res = make_metashape_result(has_warnings=True, unsupported_formats=".cr3 : 1")
        assert inst.can_create_project is True
        assert art.image_count == 1
        assert res.has_warnings is True
