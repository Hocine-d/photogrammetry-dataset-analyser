"""Tests des opérations de fichiers contrôlées (``services/file_operations.py``).

Couvre :
- ``extended_path`` (vide, Linux, Windows < 248 / >= 248, préfixé, UNC) ;
- ``check_path_length``, ``ensure_directory``, ``destination_is_free``,
  ``remove_empty_directory`` et ``safe_dataset_path`` (confinement, liens/reparse) ;
- ``move_or_rename`` : nominal, zéro écrasement (fichier/dossier/symlink cassé),
  codes ``failed_other`` / ``failed_permission`` / ``failed_io``, absence de repli copie ;
- ``archive_existing_directories`` : validation des entrées, horodatage unique,
  collisions insensibles à la casse et ``max_retries``, précontrôle, ``recreate``
  imbriqué, rollback inverse (échec de renommage et échec de recréation),
  ``ArchivePartialError`` et compatibilité des messages avec ``preparation_errors``.
"""

from __future__ import annotations

import errno
import ntpath
import os
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.exceptions import PreparationRefusedError
from gui.preparation_errors import (
    extract_archive_paths,
    folder_display_name,
    is_archive_permission_error,
)
from services import file_operations
from services.file_operations import (
    IO_RESULT,
    OTHER_RESULT,
    PERMISSION_RESULT,
    ArchivePartialError,
    FileOperationError,
    archive_existing_directories,
    check_path_length,
    destination_is_free,
    ensure_directory,
    extended_path,
    move_or_rename,
    remove_empty_directory,
    safe_dataset_path,
)

# ---------------------------------------------------------------------------
# Chemins longs, longueurs et aides élémentaires
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_path", ["", "   ", b"", b"   "])
def test_extended_path_rejects_empty(bad_path) -> None:
    with pytest.raises(ValueError, match="Chemin vide"):
        extended_path(bad_path)


def test_extended_path_non_windows_returns_path_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    sample = tmp_path / ("a" * 260)
    assert extended_path(sample) == sample
    # Compatibilité d'exécution avec ``str`` testée volontairement hors annotation.
    assert extended_path(str(sample)) == sample  # type: ignore[arg-type]


def test_extended_path_windows_threshold_unc_and_already_prefixed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(file_operations.os.path, "abspath", ntpath.abspath)

    # 247 caractères -> pas de préfixe
    short_win = "C:\\" + ("a" * 244)
    assert len(short_win) == 247
    assert str(extended_path(Path(short_win))) == short_win

    # Exactement 248 caractères -> préfixé \\?\
    at_threshold = "C:\\" + ("a" * 245)
    assert len(at_threshold) == 248
    assert str(extended_path(Path(at_threshold))) == "\\\\?\\" + at_threshold

    # Déjà préfixé (//?/ normalisé en \\?\)
    already = "\\\\?\\C:\\dossier\\photo.jpg"
    assert str(extended_path(Path(already))) == already
    # Forme alternative ``//?/`` acceptée à l'exécution malgré l'annotation ``Path``.
    assert str(extended_path("//?/C:/dossier/photo.jpg")) == already  # type: ignore[arg-type]

    # Chemin UNC >= 248 caractères -> \\?\UNC\serveur\partage\...
    unc = "\\\\serveur\\partage\\" + ("b" * 240)
    assert len(unc) >= 248
    assert str(extended_path(Path(unc))) == "\\\\?\\UNC\\serveur\\partage\\" + ("b" * 240)


def test_safe_dataset_path_allows_future_paths_and_rejects_escape(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    expected = source / "new" / "sub" / "photo.jpg"

    assert safe_dataset_path(source, "new/sub/photo.jpg") == expected
    with pytest.raises(ValueError, match="hors du dataset"):
        safe_dataset_path(source, "../outside.jpg")
    with pytest.raises(ValueError, match="hors du dataset"):
        safe_dataset_path(source, tmp_path / "absolute.jpg")


def test_safe_dataset_path_rejects_reparse_point_without_modifying_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    marked = source / "photo.jpg"
    marked.write_bytes(b"original")
    real_lstat = file_operations.os.lstat

    def fake_lstat(path):
        if Path(path) == marked:
            return SimpleNamespace(
                st_mode=0,
                st_file_attributes=file_operations._REPARSE_POINT_ATTRIBUTE,
            )
        return real_lstat(path)

    monkeypatch.setattr(file_operations.os, "lstat", fake_lstat)
    with pytest.raises(ValueError, match="reparse point"):
        safe_dataset_path(source, "photo.jpg")
    assert marked.read_bytes() == b"original"


def test_check_path_length_measures_basename_only() -> None:
    deep = Path("/" + "/".join(["d" * 100] * 3) + "/" + ("x" * 255))
    assert check_path_length(deep, limit=255)
    assert not check_path_length(Path("a" * 256), limit=255)
    assert not check_path_length(Path(""), limit=255)
    assert not check_path_length(Path("ok.jpg"), limit=0)


def test_ensure_directory_and_remove_empty_directory(tmp_path: Path) -> None:
    nested = tmp_path / "a" / "b" / "c"
    ensure_directory(nested)
    assert nested.is_dir()
    ensure_directory(nested)  # idempotent

    # Un fichier occupant le chemin lève FileExistsError (pas FileOperationError)
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")
    with pytest.raises(FileExistsError):
        ensure_directory(blocker)

    # remove_empty_directory
    assert remove_empty_directory(nested) is True
    assert not nested.exists()

    non_empty = tmp_path / "a" / "b"
    (non_empty / "keep.txt").write_text("x", encoding="utf-8")
    assert remove_empty_directory(non_empty) is False
    assert remove_empty_directory(tmp_path / "missing") is False
    assert remove_empty_directory(blocker) is False
    # Chaîne vide volontaire pour couvrir le repli de validation à l'exécution.
    assert remove_empty_directory("") is False  # type: ignore[arg-type]


def test_destination_is_free_detects_file_dir_and_broken_symlink(tmp_path: Path) -> None:
    free = tmp_path / "free.jpg"
    assert destination_is_free(free) is True

    existing_file = tmp_path / "file.jpg"
    existing_file.write_bytes(b"data")
    assert destination_is_free(existing_file) is False

    existing_dir = tmp_path / "folder"
    existing_dir.mkdir()
    assert destination_is_free(existing_dir) is False

    broken = tmp_path / "broken_link.jpg"
    try:
        broken.symlink_to(tmp_path / "never_existed.jpg")
    except (OSError, NotImplementedError):
        pytest.skip("Création de liens symboliques non autorisée sur cet OS.")
    assert destination_is_free(broken) is False


# ---------------------------------------------------------------------------
# move_or_rename
# ---------------------------------------------------------------------------


def test_move_or_rename_success_and_preserves_content(tmp_path: Path) -> None:
    src = tmp_path / "IMG_0001.JPG"
    dst = tmp_path / "sub" / "site_01.JPG"
    dst.parent.mkdir()
    src.write_bytes(b"\xff\xd8\xff\xe0payload")

    move_or_rename(src, dst)

    assert not src.exists()
    assert dst.read_bytes() == b"\xff\xd8\xff\xe0payload"


def test_move_or_rename_refuses_existing_destination_without_overwrite(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src.jpg"
    dst = tmp_path / "dst.jpg"
    src.write_bytes(b"new")
    dst.write_bytes(b"original")

    with pytest.raises(FileOperationError) as exc_info:
        move_or_rename(src, dst)

    assert exc_info.value.result_code == OTHER_RESULT
    assert src.read_bytes() == b"new"
    assert dst.read_bytes() == b"original"


def test_move_or_rename_refuses_broken_symlink_destination(tmp_path: Path) -> None:
    src = tmp_path / "src.jpg"
    dst = tmp_path / "broken.jpg"
    src.write_bytes(b"new")
    try:
        dst.symlink_to(tmp_path / "missing_target.jpg")
    except (OSError, NotImplementedError):
        pytest.skip("Création de liens symboliques non autorisée sur cet OS.")

    with pytest.raises(FileOperationError) as exc_info:
        move_or_rename(src, dst)

    assert exc_info.value.result_code == OTHER_RESULT
    assert src.exists()
    assert os.path.lexists(dst)


@pytest.mark.parametrize(
    ("raised_exc", "expected_code"),
    [
        (FileExistsError("race"), OTHER_RESULT),
        (PermissionError("locked"), PERMISSION_RESULT),
        (OSError(errno.EXDEV, "Cross-device link"), IO_RESULT),
    ],
)
def test_move_or_rename_maps_os_errors_without_copy_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raised_exc: OSError,
    expected_code: str,
) -> None:
    src = tmp_path / "src.jpg"
    dst = tmp_path / "dst.jpg"
    src.write_bytes(b"intact")

    monkeypatch.setattr(
        file_operations.os,
        "rename",
        lambda *_a, **_kw: (_ for _ in ()).throw(raised_exc),
    )

    with pytest.raises(FileOperationError) as exc_info:
        move_or_rename(src, dst)

    assert exc_info.value.result_code == expected_code
    assert src.read_bytes() == b"intact"
    assert not dst.exists()


# ---------------------------------------------------------------------------
# archive_existing_directories
# ---------------------------------------------------------------------------


def test_archive_returns_empty_when_no_directory_exists(tmp_path: Path) -> None:
    # Un fichier du même nom n'est pas un dossier -> ignoré, rien à recréer.
    (tmp_path / "_prep").write_text("not a dir", encoding="utf-8")

    archived = archive_existing_directories(
        tmp_path,
        ["_Rejected", "_prep"],
        recreate=["_Rejected", "_Rejected/Unreadable", "_prep"],
    )

    assert archived == ()
    assert not (tmp_path / "_Rejected").exists()


def test_archive_validation_rejects_invalid_inputs(tmp_path: Path) -> None:
    (tmp_path / "_prep").mkdir()

    with pytest.raises(PreparationRefusedError, match="max_retries"):
        archive_existing_directories(tmp_path, ["_prep"], max_retries=0)

    for bad in ("", " ", "../escape", "C:drive", "/abs", "bad*name", "_Rejected/Unreadable"):
        with pytest.raises(PreparationRefusedError):
            archive_existing_directories(tmp_path, [bad])

    for bad_fmt in ("", "   ", "%Y/%m", "bad:fmt"):
        with pytest.raises(PreparationRefusedError):
            archive_existing_directories(tmp_path, ["_prep"], timestamp_format=bad_fmt)


def test_archive_precheck_rejects_too_long_archive_target_before_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "keep"
    target.mkdir()
    moves: list[tuple[Path, Path]] = []

    def spy_move(src: Path, dst: Path) -> None:
        moves.append((src, dst))

    monkeypatch.setattr(file_operations, "move_or_rename", spy_move)
    def fixed() -> datetime:
        return datetime(2026, 1, 1, 0, 0, 0)

    with pytest.raises(PreparationRefusedError, match="trop long"):
        archive_existing_directories(
            tmp_path,
            ["keep"],
            timestamp_format="%Y" + ("x" * 247),
            clock=fixed,
        )

    assert moves == []
    assert target.is_dir()


@pytest.mark.parametrize("recreate_name", ["y" * 256, "y" * 256 + "/sub"])
def test_archive_precheck_rejects_too_long_recreate_name_before_rename(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recreate_name: str,
) -> None:
    prep = tmp_path / "_prep"
    prep.mkdir()
    moves: list[tuple[Path, Path]] = []

    def spy_move(src: Path, dst: Path) -> None:
        moves.append((src, dst))

    monkeypatch.setattr(file_operations, "move_or_rename", spy_move)
    def fixed() -> datetime:
        return datetime(2026, 1, 1, 0, 0, 0)

    with pytest.raises(PreparationRefusedError, match="trop long"):
        archive_existing_directories(
            tmp_path,
            ["_prep"],
            recreate=["_prep", recreate_name],
            clock=fixed,
        )

    assert moves == []
    assert prep.is_dir()


def test_archive_uses_single_timestamp_preserves_content_and_recreates(
    tmp_path: Path,
) -> None:
    rejected = tmp_path / "_Rejected"
    prep = tmp_path / "_prep"
    (rejected / "Unreadable").mkdir(parents=True)
    (rejected / "bad.jpg").write_bytes(b"rej")
    prep.mkdir()
    (prep / "plan.json").write_text("{}", encoding="utf-8")

    ticks = iter(
        [
            datetime(2026, 5, 10, 14, 30, 0),
            datetime(2026, 5, 10, 14, 30, 59),  # ne doit pas être lu
        ]
    )
    archived = archive_existing_directories(
        tmp_path,
        ["_Rejected", "_prep", "_MISSING"],
        recreate=["_Rejected", "_Rejected/Unreadable", "_prep"],
        clock=lambda: next(ticks),
    )

    assert archived == ("_Rejected_2026-05-10_143000", "_prep_2026-05-10_143000")
    assert (tmp_path / "_Rejected_2026-05-10_143000" / "bad.jpg").read_bytes() == b"rej"
    assert (tmp_path / "_prep_2026-05-10_143000" / "plan.json").read_text(encoding="utf-8") == "{}"

    # Nouveaux dossiers recréés vides
    assert rejected.is_dir() and (rejected / "Unreadable").is_dir() and prep.is_dir()
    assert list(prep.iterdir()) == []
    assert list((rejected / "Unreadable").iterdir()) == []


def test_archive_propagates_stat_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "_prep"
    target.mkdir()
    real_stat = os.stat

    def fake_stat(path, *args, **kwargs):
        if Path(path) == target:
            raise PermissionError("accès refusé")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(file_operations.os, "stat", fake_stat)
    with pytest.raises(PermissionError, match="accès refusé"):
        archive_existing_directories(
            tmp_path,
            ["_prep"],
            clock=lambda: datetime(2026, 1, 1, 0, 0, 0),
        )


def test_archive_handles_collisions_case_insensitively_and_refuses_above_max_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "_prep").mkdir()
    (tmp_path / "_prep" / "keep.txt").write_text("ok", encoding="utf-8")
    # Simule une collision insensible à la casse (Windows) via normcase.
    (tmp_path / "_PREP_2026-01-01_000000").mkdir()
    (tmp_path / "_prep_2026-01-01_000000_2").mkdir()

    monkeypatch.setattr(file_operations.os.path, "normcase", str.lower)
    def fixed() -> datetime:
        return datetime(2026, 1, 1, 0, 0, 0)

    # max_retries=2 échoue avant tout renommage
    with pytest.raises(PreparationRefusedError, match="2 tentatives"):
        archive_existing_directories(tmp_path, ["_prep"], max_retries=2, clock=fixed)
    assert (tmp_path / "_prep" / "keep.txt").read_text(encoding="utf-8") == "ok"

    # max_retries=3 trouve _3
    archived = archive_existing_directories(tmp_path, ["_prep"], max_retries=3, clock=fixed)
    assert archived == ("_prep_2026-01-01_000000_3",)
    assert (tmp_path / "_prep_2026-01-01_000000_3" / "keep.txt").read_text(encoding="utf-8") == "ok"


def test_archive_rollbacks_on_second_rename_permission_error_and_matches_error_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rejected = tmp_path / "_Rejected"
    prep = tmp_path / "_prep"
    rejected.mkdir()
    (rejected / "a.jpg").write_bytes(b"1")
    prep.mkdir()
    (prep / "b.csv").write_text("header", encoding="utf-8")

    real_move = file_operations.move_or_rename

    def flaky_move(src: Path, dst: Path) -> None:
        if src == prep and dst.name != "_prep":
            raise FileOperationError("verrouillé", result_code=PERMISSION_RESULT)
        real_move(src, dst)

    monkeypatch.setattr(file_operations, "move_or_rename", flaky_move)
    def fixed() -> datetime:
        return datetime(2026, 1, 2, 3, 4, 5)

    with pytest.raises(PreparationRefusedError) as exc_info:
        archive_existing_directories(
            tmp_path, ["_Rejected", "_prep"], recreate=["_Rejected", "_prep"], clock=fixed
        )

    msg = str(exc_info.value)
    assert is_archive_permission_error(msg)
    src_parsed, dst_parsed = extract_archive_paths(msg)
    assert dst_parsed is None
    assert folder_display_name(src_parsed) == "_prep"

    # _Rejected restauré à l'identique, aucune archive résiduelle
    assert (rejected / "a.jpg").read_bytes() == b"1"
    assert (prep / "b.csv").read_text(encoding="utf-8") == "header"
    assert not (tmp_path / "_Rejected_2026-01-02_030405").exists()


@pytest.mark.parametrize("recreate_name", ["link", "link/sub"])
def test_archive_recreate_rejects_reparse_segment_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recreate_name: str
) -> None:
    prep = tmp_path / "_prep"
    prep.mkdir()
    (prep / "plan.json").write_text("{}", encoding="utf-8")
    link = tmp_path / "link"
    link.mkdir()
    real_lstat = file_operations.os.lstat

    def fake_lstat(path):
        if Path(path) == link:
            return SimpleNamespace(
                st_mode=0,
                st_file_attributes=file_operations._REPARSE_POINT_ATTRIBUTE,
            )
        return real_lstat(path)

    monkeypatch.setattr(file_operations.os, "lstat", fake_lstat)
    def fixed() -> datetime:
        return datetime(2026, 2, 3, 4, 5, 6)

    with pytest.raises(PreparationRefusedError, match="reparse point"):
        archive_existing_directories(
            tmp_path,
            ["_prep"],
            recreate=["_prep", recreate_name],
            clock=fixed,
        )

    assert not (link / "sub").exists()
    assert (prep / "plan.json").read_text(encoding="utf-8") == "{}"
    assert not (tmp_path / "_prep_2026-02-03_040506").exists()


def test_archive_rollbacks_and_cleans_only_newly_created_dirs_when_recreate_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rejected = tmp_path / "_Rejected"
    prep = tmp_path / "_prep"
    rejected.mkdir()
    (rejected / "a.jpg").write_bytes(b"a")
    prep.mkdir()
    (prep / "b.json").write_text("b", encoding="utf-8")
    # Dossier préexistant non vide hors archivage, cité aussi dans recreate : ne doit PAS être supprimé.
    preexisting = tmp_path / "extra"
    preexisting.mkdir()
    (preexisting / "keep.txt").write_text("keep", encoding="utf-8")

    real_ensure = file_operations.ensure_directory

    def failing_ensure(path: Path) -> None:
        if path.name == "_prep":
            raise PermissionError("refus création _prep")
        real_ensure(path)

    monkeypatch.setattr(file_operations, "ensure_directory", failing_ensure)
    def fixed() -> datetime:
        return datetime(2026, 2, 3, 4, 5, 6)

    with pytest.raises(PreparationRefusedError) as exc_info:
        archive_existing_directories(
            tmp_path,
            ["_Rejected", "_prep"],
            recreate=["extra", "new_empty/sub", "_Rejected", "_Rejected/Unreadable", "_prep"],
            clock=fixed,
        )

    assert is_archive_permission_error(str(exc_info.value))
    # Les originaux sont restaurés avec leur contenu intact
    assert (rejected / "a.jpg").read_bytes() == b"a"
    assert (prep / "b.json").read_text(encoding="utf-8") == "b"
    assert (preexisting / "keep.txt").read_text(encoding="utf-8") == "keep"
    # Seul le dossier vide créé lors de cette tentative est retiré
    assert not (tmp_path / "new_empty").exists()
    assert not (tmp_path / "_Rejected_2026-02-03_040506").exists()
    assert not (tmp_path / "_prep_2026-02-03_040506").exists()


def test_archive_raises_archive_partial_error_when_rollback_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "_Rejected").mkdir()
    (tmp_path / "_prep").mkdir()

    real_move = file_operations.move_or_rename

    def failing_move(src: Path, dst: Path) -> None:
        if src.name == "_prep":
            raise FileOperationError("échec archivage", result_code=IO_RESULT)
        if dst.name == "_Rejected":
            raise FileOperationError("rollback impossible", result_code=PERMISSION_RESULT)
        real_move(src, dst)

    monkeypatch.setattr(file_operations, "move_or_rename", failing_move)
    def fixed() -> datetime:
        return datetime(2026, 3, 4, 5, 6, 7)

    with pytest.raises(ArchivePartialError) as exc_info:
        archive_existing_directories(tmp_path, ["_Rejected", "_prep"], clock=fixed)

    err = exc_info.value
    assert "archivage partiel" in str(err)
    assert err.details["planned"] == [
        ("_Rejected", "_Rejected_2026-03-04_050607"),
        ("_prep", "_prep_2026-03-04_050607"),
    ]
    assert err.details["done"] == [("_Rejected", "_Rejected_2026-03-04_050607")]
    rollback_errors = err.details["rollback_errors"]
    assert isinstance(rollback_errors, list)
    assert len(rollback_errors) == 1
    assert "_Rejected_2026-03-04_050607 → _Rejected" in rollback_errors[0]