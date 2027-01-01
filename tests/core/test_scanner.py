"""Tests du balayage du dossier source (core.dataset_scanner)."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import default_config
from core.dataset_scanner import ScanResult, count_candidates, scan_dataset


def touch(path: Path, content: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


class _DirEntryProxy:
    """Proxy de ``os.DirEntry`` surchargeant ``stat`` / ``is_symlink`` pour une cible."""

    def __init__(self, real_entry: object, target: Path, overrides: dict[str, object]) -> None:
        self._real = real_entry
        self._target = target
        self._overrides = overrides
        self.name = real_entry.name  # type: ignore[attr-defined]

    def _is_target(self) -> bool:
        return Path(self._real.path) == self._target  # type: ignore[attr-defined]

    def is_symlink(self) -> bool:
        if self._is_target() and "is_symlink" in self._overrides:
            return bool(self._overrides["is_symlink"])
        return bool(self._real.is_symlink())  # type: ignore[attr-defined]

    def stat(self, *, follow_symlinks: bool = True):
        if self._is_target():
            if "stat_error" in self._overrides:
                raise self._overrides["stat_error"]  # type: ignore[misc]
            if "lstat_mode" in self._overrides:
                return SimpleNamespace(st_mode=self._overrides["lstat_mode"])
        return self._real.stat(follow_symlinks=follow_symlinks)  # type: ignore[attr-defined]


class _ScandirProxy:
    def __init__(self, real_it: object, target: Path, overrides: dict[str, object]) -> None:
        self._real = real_it
        self._target = target
        self._overrides = overrides

    def __enter__(self) -> _ScandirProxy:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._real.close()  # type: ignore[attr-defined]

    def __iter__(self):
        for entry in self._real:  # type: ignore[union-attr]
            yield _DirEntryProxy(entry, self._target, self._overrides)


def _patch_scandir_entry(
    monkeypatch: pytest.MonkeyPatch, entry: Path, overrides: dict[str, object]
) -> None:
    real_scandir = os.scandir

    def fake_scandir(path):
        if Path(path) == entry.parent:
            return _ScandirProxy(real_scandir(path), entry, overrides)
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", fake_scandir)


def _fake_lstat_mode(monkeypatch: pytest.MonkeyPatch, entry: Path, mode: int) -> None:
    _patch_scandir_entry(monkeypatch, entry, {"lstat_mode": mode})


def _fake_symlink(
    monkeypatch: pytest.MonkeyPatch,
    link: Path,
    *,
    target_mode: int | None = None,
    stat_error: BaseException | None = None,
) -> None:
    """Simule un lien symbolique (``DirEntry.is_symlink`` / ``stat``) sans privilège Windows."""
    real_stat = os.stat
    _patch_scandir_entry(monkeypatch, link, {"is_symlink": True})

    def fake_stat(path):
        if Path(path) == link:
            if stat_error is not None:
                raise stat_error
            assert target_mode is not None
            return SimpleNamespace(st_mode=target_mode)
        return real_stat(path)

    monkeypatch.setattr(os, "stat", fake_stat)


def test_scan_classifies_candidates_ignored_files_and_subdirectories(tmp_path: Path) -> None:
    touch(tmp_path / "b.jpg")
    touch(tmp_path / "A.JPG")
    touch(tmp_path / "c.nef")
    touch(tmp_path / "notes.txt")
    touch(tmp_path / "sub" / "inside.jpg")

    result = scan_dataset(tmp_path, default_config())

    assert isinstance(result, ScanResult)
    assert result.source == tmp_path
    assert result.candidate_names == ("A.JPG", "b.jpg", "c.nef")
    assert result.ignored_files == ("notes.txt",)
    assert result.subdirectories == ("sub",)


def test_extensions_are_case_insensitive(tmp_path: Path) -> None:
    touch(tmp_path / "upper.JPEG")
    touch(tmp_path / "mixed.PnG")
    touch(tmp_path / "raw.CR3")
    touch(tmp_path / "other.TXT")

    result = scan_dataset(tmp_path, default_config())

    assert result.candidate_names == ("mixed.PnG", "raw.CR3", "upper.JPEG")
    assert result.ignored_files == ("other.TXT",)


def test_subdirectories_are_never_traversed(tmp_path: Path) -> None:
    touch(tmp_path / "sub" / "inside.jpg")
    touch(tmp_path / "sub" / "nested" / "deeper" / "inside.png")

    result = scan_dataset(tmp_path, default_config())

    assert result.candidates == ()
    assert result.subdirectories == ("sub",)


def test_other_non_image_files_are_ignored(tmp_path: Path) -> None:
    touch(tmp_path / "no_extension")
    touch(tmp_path / ".hidden")
    touch(tmp_path / "archive.zip")

    result = scan_dataset(tmp_path, default_config())

    assert result.candidates == ()
    assert result.ignored_files == (".hidden", "archive.zip", "no_extension")


def test_candidates_are_sorted_by_name(tmp_path: Path) -> None:
    names = ["z.jpg", "a.jpg", "m.jpg", "b.jpg"]
    for name in names:
        touch(tmp_path / name)

    result = scan_dataset(tmp_path, default_config())

    assert [path.name for path in result.candidates] == sorted(names)


def test_count_candidates_matches_scan(tmp_path: Path) -> None:
    touch(tmp_path / "a.jpg")
    touch(tmp_path / "b.png")
    touch(tmp_path / "readme.txt")

    assert count_candidates(tmp_path, default_config()) == 2


def test_custom_extensions_are_respected(tmp_path: Path) -> None:
    touch(tmp_path / "a.jpg")
    touch(tmp_path / "b.custom")
    config = {
        "scan": {
            "pixel_extensions": [".custom"],
            "metadata_only_extensions": [],
            "follow_symlinks": False,
        }
    }

    result = scan_dataset(tmp_path, config)

    assert result.candidate_names == ("b.custom",)
    assert result.ignored_files == ("a.jpg",)


def test_scan_propagates_lstat_access_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    touch(tmp_path / "a.jpg")
    secret = touch(tmp_path / "secret.jpg")
    _patch_scandir_entry(
        monkeypatch, secret, {"stat_error": PermissionError("accès refusé")}
    )
    with pytest.raises(PermissionError, match="accès refusé"):
        scan_dataset(tmp_path, default_config())


def test_missing_source_raises_os_error(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        scan_dataset(tmp_path / "missing", default_config())


def test_source_file_instead_of_directory_raises_os_error(tmp_path: Path) -> None:
    file_path = touch(tmp_path / "a.jpg")
    with pytest.raises(OSError):
        scan_dataset(file_path, default_config())


def test_scan_ignores_entry_deleted_between_iterdir_and_lstat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    touch(tmp_path / "kept.jpg")
    vanished = touch(tmp_path / "vanished.jpg")
    _patch_scandir_entry(
        monkeypatch, vanished, {"stat_error": FileNotFoundError("entrée supprimée")}
    )

    result = scan_dataset(tmp_path, default_config())

    assert result.candidate_names == ("kept.jpg",)
    assert result.ignored_files == ("vanished.jpg",)


def test_scan_ignores_symlink_to_file_when_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    touch(tmp_path / "real.jpg")
    link = touch(tmp_path / "link.jpg")
    _fake_symlink(monkeypatch, link, target_mode=stat.S_IFREG | 0o644)

    result = scan_dataset(tmp_path, default_config())

    assert result.candidate_names == ("real.jpg",)
    assert result.ignored_files == ("link.jpg",)


def test_scan_follows_symlink_to_image_file_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    touch(tmp_path / "real.jpg")
    link = touch(tmp_path / "link.jpg")
    _fake_symlink(monkeypatch, link, target_mode=stat.S_IFREG | 0o644)
    config = default_config()
    config["scan"]["follow_symlinks"] = True

    result = scan_dataset(tmp_path, config)

    assert result.candidate_names == ("link.jpg", "real.jpg")
    assert result.ignored_files == ()


def test_scan_classifies_symlink_to_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "real_dir").mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.mkdir()
    _fake_symlink(monkeypatch, link_dir, target_mode=stat.S_IFDIR | 0o755)

    not_followed = scan_dataset(tmp_path, default_config())

    assert not_followed.subdirectories == ("link_dir", "real_dir")
    assert not_followed.candidates == ()
    assert not_followed.ignored_files == ()

    config = default_config()
    config["scan"]["follow_symlinks"] = True
    followed = scan_dataset(tmp_path, config)

    assert followed.subdirectories == ("real_dir",)
    assert followed.ignored_files == ("link_dir",)
    assert followed.candidates == ()


def test_scan_ignores_broken_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = touch(tmp_path / "broken.jpg")
    _fake_symlink(monkeypatch, link, stat_error=FileNotFoundError("cible absente"))

    result = scan_dataset(tmp_path, default_config())

    assert result.candidates == ()
    assert result.ignored_files == ("broken.jpg",)


def test_scan_propagates_stat_access_error_on_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = touch(tmp_path / "link.jpg")
    _fake_symlink(monkeypatch, link, stat_error=OSError("cible inaccessible"))

    with pytest.raises(OSError, match="cible inaccessible"):
        scan_dataset(tmp_path, default_config())


def test_scan_ignores_non_regular_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fifo = touch(tmp_path / "pipe.jpg")
    _fake_lstat_mode(monkeypatch, fifo, stat.S_IFIFO | 0o600)

    result = scan_dataset(tmp_path, default_config())

    assert result.candidates == ()
    assert result.ignored_files == ("pipe.jpg",)
