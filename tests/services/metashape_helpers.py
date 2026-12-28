"""Helpers partagés des tests Metashape (non collectés).

Doubles de processus et de registre Windows, fabriques de fichiers de
préparation (mapping, plan, exécutable) et fixture d'isolation des registres
de processus de ``services.metashape_launcher``.
"""

from __future__ import annotations

import csv
import json
import subprocess
import types
from pathlib import Path
from typing import Any, Literal, Self

import pytest

from readers.file_fingerprint import FINGERPRINT_ALGORITHM
from services import file_operations, metashape_launcher
from services.dataset_preparer import (
    CSV_COLUMNS,
    MAPPING_FILENAME,
    PLAN_FILENAME,
    PLAN_SCHEMA_VERSION,
)
from services.metashape_launcher import MetashapeEdition, MetashapeInstallation


def write_exe(path: Path, content: bytes = b"MZ") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def mark_reparse_point(monkeypatch: pytest.MonkeyPatch, marked: Path) -> None:
    """Simule un reparse point Windows sans créer de lien réel."""
    real_lstat = file_operations.os.lstat

    def fake_lstat(path):
        if Path(path) == marked:
            return types.SimpleNamespace(
                st_mode=0,
                st_file_attributes=file_operations._REPARSE_POINT_ATTRIBUTE,
            )
        return real_lstat(path)

    monkeypatch.setattr(file_operations.os, "lstat", fake_lstat)


def mapping_row(
    destination: str,
    *,
    source: str | None = None,
    status: str = "Accepted",
    result: str = "renamed",
) -> dict[str, str]:
    src = source or destination
    return {
        "timestamp": "2026-01-01T00:00:00",
        "status": status,
        "source_relative_path": src,
        "source_name": Path(src).name,
        "source_size_bytes": "1",
        "source_mtime_ns": "1",
        "source_integrity_fingerprint": "",
        "source_quick_hash": "",
        "source_sha256_full": "",
        "destination_relative_path": destination,
        "destination_name": Path(destination).name if destination else "",
        "operation_result": result,
        "operation_error": "",
    }


def write_mapping(source: Path, rows: list[dict[str, str]], prep_name: str = "_prep") -> Path:
    prep = source / prep_name
    prep.mkdir(parents=True, exist_ok=True)
    path = prep / MAPPING_FILENAME
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return path


def write_plan(
    source: Path,
    operations: list[dict[str, Any]],
    *,
    mode: str = "partial",
    schema_version: Any = PLAN_SCHEMA_VERSION,
    algorithm: Any = FINGERPRINT_ALGORITHM,
    dataset_name: Any = "dataset",
) -> None:
    prep = source / "_prep"
    prep.mkdir(parents=True, exist_ok=True)
    (prep / PLAN_FILENAME).write_text(
        json.dumps({
            "schema_version": schema_version,
            "dataset_name": dataset_name,
            "integrity_mode": mode,
            "integrity_fingerprint_algorithm": algorithm,
            "operations": operations,
        }),
        encoding="utf-8",
    )


def installation(
    executable: Path,
    *,
    version: str | None = "2.2.1",
    edition: MetashapeEdition = MetashapeEdition.PRO,
) -> MetashapeInstallation:
    return MetashapeInstallation(
        executable=executable, version=version, edition=edition, source="config"
    )


def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralise la détection système réelle et la variable d'environnement."""
    monkeypatch.delenv(metashape_launcher.METASHAPE_PATH_ENV, raising=False)
    monkeypatch.setattr(metashape_launcher, "read_registry_install_dir", lambda *a: None)
    monkeypatch.setattr(metashape_launcher, "_STANDARD_PATHS", ())


@pytest.fixture(autouse=True)
def reset_launched_registry(monkeypatch: pytest.MonkeyPatch):
    """Isole les registres globaux de processus et de verrous entre deux tests."""
    monkeypatch.setattr(metashape_launcher, "_LAUNCHED", {})
    monkeypatch.setattr(metashape_launcher, "_PENDING_LAUNCHES", set())
    monkeypatch.setattr(metashape_launcher, "_CREATION_LOCKS", {})


class _FakeStdout:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeProcess:
    def __init__(
        self,
        *,
        output: str | bytes = "sortie",
        returncode: int | None = 0,
        timeout_first: bool = False,
        poll: int | None = None,
        wait_timeouts: int = 0,
        timeout_output: str | bytes | None = None,
    ) -> None:
        self.output = output
        self.returncode = returncode
        self.timeout_first = timeout_first
        self.poll_value = poll
        self.wait_timeouts = wait_timeouts
        self.timeout_output = timeout_output
        self.communicate_calls = 0
        self.terminated = 0
        self.killed = 0
        self.stdout = _FakeStdout()

    def communicate(self, timeout=None):
        self.communicate_calls += 1
        if self.timeout_first:
            self.timeout_first = False
            raise subprocess.TimeoutExpired(
                cmd="metashape.exe", timeout=timeout, output=self.timeout_output
            )
        return self.output, None

    def poll(self):
        return self.poll_value

    def terminate(self) -> None:
        self.terminated += 1

    def kill(self) -> None:
        self.killed += 1

    def wait(self, timeout=None):
        if self.wait_timeouts:
            self.wait_timeouts -= 1
            raise subprocess.TimeoutExpired(cmd="metashape.exe", timeout=timeout)
        self.returncode = -15
        return self.returncode


class _FakeRegKey:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> Literal[False]:
        return False


class _FakeWinreg:
    """Simule ``winreg`` pour tester ``_read_uninstall_version`` hors Windows."""

    HKEY_LOCAL_MACHINE = "HKLM"
    HKEY_CURRENT_USER = "HKCU"
    KEY_READ = 1
    KEY_WOW64_64KEY = 256
    KEY_WOW64_32KEY = 512

    def __init__(self, tree: dict[tuple[str, str, int], dict[str, dict[str, str]]]) -> None:
        self._tree = tree

    def OpenKey(
        self,
        key_or_hive: Any,
        sub_key: str,
        _reserved: int = 0,
        access: int = 0,
    ) -> _FakeRegKey:
        if isinstance(key_or_hive, _FakeRegKey):
            if sub_key not in key_or_hive.data:
                raise OSError(f"Sous-clé absente : {sub_key}")
            return _FakeRegKey(key_or_hive.data[sub_key])
        entry = self._tree.get((key_or_hive, sub_key, access))
        if entry is None:
            raise OSError(f"Clé absente : {(key_or_hive, sub_key, access)}")
        return _FakeRegKey(entry)

    def QueryInfoKey(self, key: _FakeRegKey) -> tuple[int, int, int]:
        return (len(key.data), 0, 0)

    def EnumKey(self, key: _FakeRegKey, index: int) -> str:
        return list(key.data.keys())[index]

    def QueryValueEx(self, key: _FakeRegKey, name: str) -> tuple[str, int]:
        if name not in key.data:
            raise OSError(f"Valeur absente : {name}")
        return (key.data[name], 1)


class TrackedProcess:
    def __init__(self, return_code=None) -> None:
        self.return_code = return_code
        self.poll_count = 0

    def poll(self):
        self.poll_count += 1
        return self.return_code
