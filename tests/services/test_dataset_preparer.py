"""Tests de la préparation du dataset (``services/dataset_preparer.py``).

Couvre :
- ``sanitize_dataset_name`` (nettoyage, longueur, caractères et noms réservés Windows) ;
- ``DatasetPreparer.precheck`` (dossiers vides, artefacts non bloquants, blocages,
  options ``reject_if_rejected_exists`` et ``reject_if_prep_dir_exists``) ;
- ``DatasetPreparer.build_plan`` (refus, tri chronologique + subsec, ``minimumdigits``,
  ``keep_names``, conflits, collisions insensibles à la casse, cycles vs chaînes
  acycliques, précontrôle) ;
- ``DatasetPreparer.execute`` (déplacements, renommage chaîné, callbacks de
  progression, isolation des erreurs E/S, ``keep_names`` / ``skipped_already_done``,
  collisions et absences tardives, plan v1, CSV 13 col., manifeste v1, annulation
  sans manifeste, espace faible, mutations tardives à taille/mtime conservés) ;
- ``DatasetPreparer.load_plan``, ``read_mapping_rows`` et ``resume`` (corruptions
  JSON/CSV, coupure UTF-8/en-tête CSV, coupure entre ``os.rename`` et écriture CSV,
  vérification d'identité / mode ``full`` figé dans le plan, non-rejeu des échecs,
  reprise idempotente, absence/collision à la reprise, annulation de reprise) ;
- ``DatasetPreparer.archive_artifacts`` et ``check_summary_invariants`` ;
- verrou interprocessus, réentrance du worker, création exclusive des artefacts,
  revalidation des plans et refus des liens/reparse points.
"""

from __future__ import annotations

import csv
import json
import os
import shutil
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from config.defaults import default_config
from core.decisions import DecisionSnapshot
from core.exceptions import PreparationRefusedError, RenamingConflictError
from core.models import PhotoStatus, ReadResult
from readers.file_fingerprint import compute_integrity_fingerprint, compute_sha256_full
from services import dataset_preparer, file_operations
from services.dataset_preparer import (
    CSV_COLUMNS,
    MANIFEST_SCHEMA_VERSION,
    PLAN_SCHEMA_VERSION,
    DatasetPreparer,
    JournalCSV,
    PreparationCallbacks,
    check_summary_invariants,
    read_mapping_rows,
    sanitize_dataset_name,
)
from services.file_operations import FileOperationError
from tests.factories import (
    make_operation,
    make_photo,
    make_preparation_summary,
    make_report,
)


@pytest.fixture(autouse=True)
def _isolate_operation_locks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Redirige les verrous hors du dataset, dans un dossier propre au test."""
    lock_root = tmp_path.parent / "operation-locks" / tmp_path.name
    monkeypatch.setattr(
        dataset_preparer, "_lock_base_dir", lambda: lock_root, raising=False
    )


def _write_photo(folder: Path, name: str, content: bytes):
    """Crée un fichier réel et retourne un PhotoRecord aligné sur son stat/empreinte."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(content)
    st = path.stat()
    return make_photo(
        name,
        size_bytes=st.st_size,
        mtime=st.st_mtime_ns / 1_000_000_000,
        mtime_ns=st.st_mtime_ns,
        integrity_fingerprint=compute_integrity_fingerprint(path),
        sha256_full=compute_sha256_full(path),
    )


def _rewrite_first_mapping_row(preparer: DatasetPreparer, **updates: str) -> None:
    rows = read_mapping_rows(preparer.mapping_path)
    assert rows
    row = dict(rows[0])
    row.update(updates)
    with preparer.mapping_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS, lineterminator="\r\n")
        writer.writeheader()
        writer.writerow(row)


# ---------------------------------------------------------------------------
# sanitize_dataset_name
# ---------------------------------------------------------------------------


def test_sanitize_dataset_name_cleans_and_rejects_invalid_names() -> None:
    assert sanitize_dataset_name("  mon-site.. ") == "mon-site"
    assert sanitize_dataset_name("CONSOLE") == "CONSOLE"

    for invalid in (
        "",
        "   ",
        "...",
        "a" * 101,
        "a/b",
        "a\\b",
        "bad:name",
        "bad*name",
        "bad?name",
        'bad"name',
        "bad<name>",
        "bad|name",
        "ctrl\nchar",
        "CON",
        "prn.txt",
        "NUL ",
        "com1",
        "LPT9.proj",
        "-mon-site",
        "  -option",
    ):
        with pytest.raises(PreparationRefusedError):
            sanitize_dataset_name(invalid)


# ---------------------------------------------------------------------------
# precheck
# ---------------------------------------------------------------------------


def test_precheck_empty_and_non_blocking_artifacts(tmp_path: Path) -> None:
    cfg = default_config()
    p1 = _write_photo(tmp_path, "a.jpg", b"aaa")
    report = make_report(source_path=tmp_path, photos=(p1,))
    preparer = DatasetPreparer(cfg, tmp_path, report)

    pre_clean = preparer.precheck()
    assert pre_clean.can_proceed is True
    assert not pre_clean.artifact_exists

    # _Rejected/ avec un sous-dossier vide et _prep/ sans plan/mapping ne bloquent pas.
    (tmp_path / "_Rejected" / "Unreadable").mkdir(parents=True)
    (tmp_path / "_prep" / "reports").mkdir(parents=True)
    (tmp_path / "_prep" / "exif_edit_mapping.csv").write_text("x", encoding="utf-8")

    pre_non_blocking = preparer.precheck()
    assert pre_non_blocking.can_proceed is True
    assert pre_non_blocking.rejected_exists is False
    assert pre_non_blocking.prep_dir_exists is True


def test_precheck_blocks_with_and_without_readable_mapping_and_respects_config(
    tmp_path: Path,
) -> None:
    cfg = default_config()
    p1 = _write_photo(tmp_path, "a.jpg", b"aaa")
    report = make_report(source_path=tmp_path, photos=(p1,))
    preparer = DatasetPreparer(cfg, tmp_path, report)

    (tmp_path / "_Rejected").mkdir()
    (tmp_path / "_Rejected" / "old.jpg").write_bytes(b"old")

    pre_no_map = preparer.precheck()
    assert pre_no_map.can_proceed is False
    assert pre_no_map.rejected_exists is True
    assert pre_no_map.rename_mapping_readable is False
    assert pre_no_map.resume_possible is False

    # Mapping vide (0 octet) ou limité à un préfixe BOM+en-tête tronqué reste non lisible
    (tmp_path / "_prep").mkdir()
    (tmp_path / "_prep" / "rename_mapping.csv").write_bytes(b"")
    assert preparer.precheck().rename_mapping_readable is False

    (tmp_path / "_prep" / "rename_mapping.csv").write_bytes(b"\xef\xbb\xbftimestamp")
    assert preparer.precheck().rename_mapping_readable is False
    assert read_mapping_rows(preparer.mapping_path) == []

    # Mapping avec en-tête valide mais sans plan : archivable, pas reprenable
    (tmp_path / "_prep" / "rename_mapping.csv").write_bytes(
        ("\ufeff" + ",".join(CSV_COLUMNS) + "\r\n").encode("utf-8")
    )
    pre_map_only = preparer.precheck()
    assert pre_map_only.rename_mapping_readable is True
    assert pre_map_only.resume_possible is False

    # Désactivation explicite des refus de précontrôle via la configuration
    cfg_allow = default_config()
    cfg_allow["preparation"]["reject_if_rejected_exists"] = False
    cfg_allow["preparation"]["reject_if_prep_dir_exists"] = False
    preparer_allow = DatasetPreparer(cfg_allow, tmp_path, report)
    assert preparer_allow.precheck().can_proceed is True


# ---------------------------------------------------------------------------
# build_plan : refus, tri, minimumdigits, keep_names, conflits & chaînes
# ---------------------------------------------------------------------------


def test_build_plan_refusals_for_decisions_and_read_results(tmp_path: Path) -> None:
    cfg = default_config()
    p_ok = _write_photo(tmp_path, "ok.jpg", b"ok")
    (tmp_path / "bad.jpg").write_bytes(b"xx")
    p_bad = make_photo(
        "bad.jpg",
        read_result=ReadResult.UNREADABLE,
        read_error="corrompu",
        size_bytes=2,
        mtime_ns=1,
        integrity_fingerprint=None,
    )
    p_unsup_disk = _write_photo(tmp_path, "weird.xyz", b"xyz")
    p_unsup = make_photo(
        "weird.xyz",
        read_result=ReadResult.UNSUPPORTED,
        size_bytes=p_unsup_disk.size_bytes,
        mtime=p_unsup_disk.mtime,
        mtime_ns=p_unsup_disk.mtime_ns,
        integrity_fingerprint=p_unsup_disk.integrity_fingerprint,
    )

    # 1. Statuts to_review refusés par défaut
    report1 = make_report(source_path=tmp_path, photos=(p_ok,))
    prep1 = DatasetPreparer(cfg, tmp_path, report1)
    with pytest.raises(PreparationRefusedError, match="À examiner"):
        prep1.build_plan("site", DecisionSnapshot({"ok.jpg": PhotoStatus.TO_REVIEW}))

    # 2. Aucune photo conservée
    with pytest.raises(PreparationRefusedError, match="Aucune photographie"):
        prep1.build_plan("site", DecisionSnapshot({"ok.jpg": PhotoStatus.REJECTED}))

    # 3. Décision manquante
    with pytest.raises(PreparationRefusedError, match="pas de décision"):
        prep1.build_plan("site", DecisionSnapshot({}))

    # 4. Illisible conservée
    report2 = make_report(source_path=tmp_path, photos=(p_ok, p_bad))
    prep2 = DatasetPreparer(cfg, tmp_path, report2)
    with pytest.raises(PreparationRefusedError, match="illisible"):
        prep2.build_plan(
            "site",
            DecisionSnapshot({"ok.jpg": PhotoStatus.KEPT, "bad.jpg": PhotoStatus.KEPT}),
        )

    # 5. Non supportée conservée refusée (rejetée est autorisée)
    report3 = make_report(source_path=tmp_path, photos=(p_ok, p_unsup))
    prep3 = DatasetPreparer(cfg, tmp_path, report3)
    with pytest.raises(PreparationRefusedError, match="non supporté"):
        prep3.build_plan(
            "site",
            DecisionSnapshot({"ok.jpg": PhotoStatus.KEPT, "weird.xyz": PhotoStatus.KEPT}),
        )
    plan_rej_unsup = prep3.build_plan(
        "site",
        DecisionSnapshot({"ok.jpg": PhotoStatus.KEPT, "weird.xyz": PhotoStatus.REJECTED}),
    )
    assert any(
        op.destination_relative_path == "_Rejected/weird.xyz"
        for op in plan_rej_unsup.operations
    )


def test_build_plan_chronological_subsec_sorting_and_extension_preservation(
    tmp_path: Path,
) -> None:
    cfg = default_config()
    cfg["preparation"]["minimumdigits"] = 4

    for fname, content in (
        ("a.jpeg", b"aaa"),
        ("b.JPG", b"bbb"),
        ("z.JPG", b"zzz"),
        ("nodate.png", b"nnn"),
    ):
        (tmp_path / fname).write_bytes(content)

    def rec(name: str, dt=None, subsec=None):
        p = tmp_path / name
        st = p.stat()
        return make_photo(
            name,
            extension=p.suffix,
            size_bytes=st.st_size,
            mtime_ns=st.st_mtime_ns,
            integrity_fingerprint=compute_integrity_fingerprint(p),
            datetime_original=dt,
            subsec=subsec,
        )

    # Heure murale identique -> départagé par subsec ; sans date en dernier ; extension conservée.
    photos = (
        rec("nodate.png", None, None),
        rec("z.JPG", datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC), "9"),
        rec("b.JPG", datetime(2026, 6, 1, 12, 0, 0), "20"),
        rec("a.jpeg", datetime(2026, 6, 1, 11, 59, 59), None),
    )
    report = make_report(source_path=tmp_path, photos=photos)
    preparer = DatasetPreparer(cfg, tmp_path, report)
    decisions = DecisionSnapshot({p.relative_path: PhotoStatus.KEPT for p in photos})

    plan = preparer.build_plan("chantier", decisions)
    mapping = {op.source_relative_path: op.destination_relative_path for op in plan.operations}
    assert mapping == {
        "a.jpeg": "chantier_0001.jpeg",
        "b.JPG": "chantier_0002.JPG",  # subsec "20" (200_000 us) < "9" (900_000 us)
        "z.JPG": "chantier_0003.JPG",
        "nodate.png": "chantier_0004.png",
    }


def test_build_plan_start_index_numbering_and_width(tmp_path: Path) -> None:
    cfg = default_config()
    photos = tuple(
        _write_photo(tmp_path, f"{name}.jpg", bytes([i + 1])) for i, name in enumerate("abcde")
    )
    report = make_report(source_path=tmp_path, photos=photos)
    preparer = DatasetPreparer(cfg, tmp_path, report)
    decisions = DecisionSnapshot({p.relative_path: PhotoStatus.KEPT for p in photos})

    def destinations(start_index: int) -> list[str]:
        plan = preparer.build_plan("site", decisions, start_index=start_index)
        return [str(op.destination_relative_path) for op in plan.operations]

    assert destinations(1) == [
        "site_01.jpg", "site_02.jpg", "site_03.jpg", "site_04.jpg", "site_05.jpg",
    ]
    assert destinations(0) == [
        "site_00.jpg", "site_01.jpg", "site_02.jpg", "site_03.jpg", "site_04.jpg",
    ]
    assert destinations(5) == [
        "site_05.jpg", "site_06.jpg", "site_07.jpg", "site_08.jpg", "site_09.jpg",
    ]
    # Le dernier numéro (102) impose 3 chiffres à toute la série.
    assert destinations(98) == [
        "site_098.jpg", "site_099.jpg", "site_100.jpg", "site_101.jpg", "site_102.jpg",
    ]
    assert dataset_preparer.rename_numbering_width(2, 5, 98) == 3
    assert dataset_preparer.rename_numbering_width(4, 5, 1) == 4
    assert dataset_preparer.rename_numbering_width(2, 0, 1) == 2


@pytest.mark.parametrize("bad_start", [-1, True, False, 1.5, "5", None])
def test_build_plan_rejects_invalid_start_index(tmp_path: Path, bad_start: object) -> None:
    cfg = default_config()
    p1 = _write_photo(tmp_path, "a.jpg", b"aaa")
    report = make_report(source_path=tmp_path, photos=(p1,))
    preparer = DatasetPreparer(cfg, tmp_path, report)
    decisions = DecisionSnapshot({"a.jpg": PhotoStatus.KEPT})
    with pytest.raises(PreparationRefusedError, match="numéro de départ"):
        preparer.build_plan("site", decisions, start_index=bad_start)  # type: ignore[arg-type]


def test_build_plan_start_index_conflict_with_existing_file(tmp_path: Path) -> None:
    cfg = default_config()
    p1 = _write_photo(tmp_path, "a.jpg", b"aaa")
    p2 = _write_photo(tmp_path, "b.jpg", b"bbb")
    (tmp_path / "site_05.jpg").write_bytes(b"existant")
    report = make_report(source_path=tmp_path, photos=(p1, p2))
    preparer = DatasetPreparer(cfg, tmp_path, report)
    decisions = DecisionSnapshot({"a.jpg": PhotoStatus.KEPT, "b.jpg": PhotoStatus.KEPT})
    # Départ 1 : aucune collision ; départ 5 : site_05.jpg est déjà occupé hors plan.
    assert [
        op.destination_relative_path
        for op in preparer.build_plan("site", decisions).operations
    ] == ["site_01.jpg", "site_02.jpg"]
    with pytest.raises(RenamingConflictError) as exc_info:
        preparer.build_plan("site", decisions, start_index=5)
    assert any("site_05.jpg" in conflict for conflict in exc_info.value.conflicts)


def test_build_plan_and_execute_keep_names_mode(tmp_path: Path) -> None:
    cfg = default_config()
    p1 = _write_photo(tmp_path, "IMG_10.JPG", b"111")
    p2 = _write_photo(tmp_path, "IMG_20.JPG", b"222")
    report = make_report(
        source_path=tmp_path, default_dataset_name="mon_vol", photos=(p1, p2)
    )
    preparer = DatasetPreparer(cfg, tmp_path, report)
    plan = preparer.build_plan(
        "???",
        DecisionSnapshot({"IMG_10.JPG": PhotoStatus.KEPT, "IMG_20.JPG": PhotoStatus.REJECTED}),
        keep_names=True,
    )
    assert plan.dataset_name == "mon_vol"
    by_src = {op.source_relative_path: op for op in plan.operations}
    assert by_src["IMG_10.JPG"].destination_relative_path == "IMG_10.JPG"
    assert by_src["IMG_10.JPG"].already_done is True
    assert by_src["IMG_20.JPG"].destination_relative_path == "_Rejected/IMG_20.JPG"

    summary = preparer.execute(plan)
    assert check_summary_invariants(summary) == []
    assert summary.skipped_count == 1
    assert summary.moved_count == 1
    assert summary.renamed_count == 0
    assert summary.failed_count == 0
    by_exec_src = {op.source_relative_path: op for op in summary.operations}
    assert by_exec_src["IMG_10.JPG"].operation_result == "skipped_already_done"
    assert by_exec_src["IMG_20.JPG"].operation_result == "moved"
    assert (tmp_path / "IMG_10.JPG").read_bytes() == b"111"
    assert (tmp_path / "_Rejected" / "IMG_20.JPG").read_bytes() == b"222"


def test_build_plan_detects_conflicts_cycles_and_orders_acyclic_chains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = default_config()

    # 1. Occupant hors plan : destination site_01.jpg déjà prise par un fichier étranger.
    p1 = _write_photo(tmp_path, "raw.jpg", b"raw")
    (tmp_path / "site_01.jpg").write_bytes(b"foreign")
    prep1 = DatasetPreparer(cfg, tmp_path, make_report(source_path=tmp_path, photos=(p1,)))
    with pytest.raises(RenamingConflictError) as exc_foreign:
        prep1.build_plan("site", DecisionSnapshot({"raw.jpg": PhotoStatus.KEPT}))
    assert any("hors plan" in c for c in exc_foreign.value.conflicts)
    (tmp_path / "site_01.jpg").unlink()
    (tmp_path / "raw.jpg").unlink()

    # 2. Collision insensible à la casse (portable Windows + Linux via _check_destination_conflicts)
    monkeypatch.setattr(dataset_preparer.os.path, "normcase", str.lower)
    p_a = make_photo("a.jpg")
    p_b = make_photo("b.jpg")
    prep_case = DatasetPreparer(cfg, tmp_path, make_report(source_path=tmp_path, photos=(p_a, p_b)))
    with pytest.raises(RenamingConflictError) as exc_case:
        prep_case._check_destination_conflicts(
            [p_a, p_b],
            {"a.jpg": "site_01.JPG", "b.jpg": "site_01.jpg"},
            [],
        )
    assert any("casse près" in c for c in exc_case.value.conflicts)
    monkeypatch.undo()

    # 3. Cycle fermé : site_01.jpg -> site_02.jpg et site_02.jpg -> site_01.jpg
    c1 = _write_photo(tmp_path, "site_02.jpg", b"first")
    c2 = _write_photo(tmp_path, "site_01.jpg", b"second")
    c1 = make_photo(
        "site_02.jpg",
        size_bytes=c1.size_bytes,
        mtime_ns=c1.mtime_ns,
        integrity_fingerprint=c1.integrity_fingerprint,
        datetime_original=datetime(2026, 1, 1, 10, 0, 1),
    )
    c2 = make_photo(
        "site_01.jpg",
        size_bytes=c2.size_bytes,
        mtime_ns=c2.mtime_ns,
        integrity_fingerprint=c2.integrity_fingerprint,
        datetime_original=datetime(2026, 1, 1, 10, 0, 2),
    )
    prep_cycle = DatasetPreparer(
        cfg, tmp_path, make_report(source_path=tmp_path, photos=(c1, c2))
    )
    with pytest.raises(RenamingConflictError) as exc_cycle:
        prep_cycle.build_plan(
            "site",
            DecisionSnapshot({"site_02.jpg": PhotoStatus.KEPT, "site_01.jpg": PhotoStatus.KEPT}),
        )
    assert any("Cycle" in c for c in exc_cycle.value.conflicts)

    # 4. Occupant en plan mais bloqué au précontrôle (modifié depuis l'analyse) -> refus
    (tmp_path / "site_01.jpg").write_bytes(b"mutated-after-analysis")
    prep_blocked_occ = DatasetPreparer(
        cfg, tmp_path, make_report(source_path=tmp_path, photos=(c1, c2))
    )
    with pytest.raises(RenamingConflictError) as exc_blocked:
        prep_blocked_occ.build_plan(
            "site",
            DecisionSnapshot({"site_02.jpg": PhotoStatus.KEPT, "site_01.jpg": PhotoStatus.KEPT}),
        )
    assert any("précontrôle" in c for c in exc_blocked.value.conflicts)

    # 5. Chaîne acyclique : early.jpg -> site_01.jpg, site_01.jpg -> site_02.jpg, site_02.jpg -> site_03.jpg
    (tmp_path / "site_01.jpg").unlink()
    (tmp_path / "site_02.jpg").unlink()
    s0 = _write_photo(tmp_path, "early.jpg", b"zero")
    s1 = _write_photo(tmp_path, "site_01.jpg", b"one")
    s2 = _write_photo(tmp_path, "site_02.jpg", b"two")
    s0 = make_photo(
        "early.jpg",
        size_bytes=s0.size_bytes,
        mtime_ns=s0.mtime_ns,
        integrity_fingerprint=s0.integrity_fingerprint,
        datetime_original=datetime(2026, 1, 1, 10, 0, 0),
    )
    s1 = make_photo(
        "site_01.jpg",
        size_bytes=s1.size_bytes,
        mtime_ns=s1.mtime_ns,
        integrity_fingerprint=s1.integrity_fingerprint,
        datetime_original=datetime(2026, 1, 1, 10, 0, 1),
    )
    s2 = make_photo(
        "site_02.jpg",
        size_bytes=s2.size_bytes,
        mtime_ns=s2.mtime_ns,
        integrity_fingerprint=s2.integrity_fingerprint,
        datetime_original=datetime(2026, 1, 1, 10, 0, 2),
    )
    prep_chain = DatasetPreparer(
        cfg, tmp_path, make_report(source_path=tmp_path, photos=(s0, s1, s2))
    )
    plan_chain = prep_chain.build_plan(
        "site",
        DecisionSnapshot({
            "early.jpg": PhotoStatus.KEPT,
            "site_01.jpg": PhotoStatus.KEPT,
            "site_02.jpg": PhotoStatus.KEPT,
        }),
    )
    exec_order = [op.source_relative_path for op in plan_chain.operations]
    assert exec_order.index("site_02.jpg") < exec_order.index("site_01.jpg")
    assert exec_order.index("site_01.jpg") < exec_order.index("early.jpg")

    summary = prep_chain.execute(plan_chain)
    assert summary.is_successful()
    assert (tmp_path / "site_01.jpg").read_bytes() == b"zero"
    assert (tmp_path / "site_02.jpg").read_bytes() == b"one"
    assert (tmp_path / "site_03.jpg").read_bytes() == b"two"


def test_build_plan_ignores_non_ready_renames_in_cycle_detection(
    tmp_path: Path,
) -> None:
    cfg = default_config()
    c1 = replace(
        _write_photo(tmp_path, "site_02.jpg", b"first"),
        integrity_fingerprint=None,
        datetime_original=datetime(2026, 1, 1, 10, 0, 1),
    )
    c2 = replace(
        _write_photo(tmp_path, "site_01.jpg", b"second"),
        integrity_fingerprint=None,
        datetime_original=datetime(2026, 1, 1, 10, 0, 2),
    )
    prep = DatasetPreparer(
        cfg, tmp_path, make_report(source_path=tmp_path, photos=(c1, c2))
    )

    plan = prep.build_plan(
        "site",
        DecisionSnapshot({
            "site_02.jpg": PhotoStatus.KEPT,
            "site_01.jpg": PhotoStatus.KEPT,
        }),
    )

    assert [op.preflight_result for op in plan.operations] == [
        "skipped_integrity_unavailable",
        "skipped_integrity_unavailable",
    ]
    assert {
        op.source_relative_path: op.destination_relative_path
        for op in plan.operations
    } == {"site_02.jpg": "site_01.jpg", "site_01.jpg": "site_02.jpg"}

    summary = prep.execute(plan)
    assert summary.skipped_count == 2
    assert summary.renamed_count == 0
    assert (tmp_path / "site_01.jpg").read_bytes() == b"second"
    assert (tmp_path / "site_02.jpg").read_bytes() == b"first"


# ---------------------------------------------------------------------------
# execute : artefacts, schémas JSON/CSV, callbacks, isolation, annulation & mutations
# ---------------------------------------------------------------------------


def test_execute_full_workflow_writes_plan_csv_and_manifest_schemas(
    tmp_path: Path,
) -> None:
    cfg = default_config()
    cfg["preparation"]["integrity_mode"] = "full"

    p_keep = _write_photo(tmp_path, "k.jpg", b"keep-bytes")
    p_rej = _write_photo(tmp_path, "r.jpg", b"rej-bytes")
    p_unr = _write_photo(tmp_path, "u.jpg", b"bad-bytes")
    p_unr = make_photo(
        "u.jpg",
        read_result=ReadResult.UNREADABLE,
        read_error="corrompu",
        size_bytes=p_unr.size_bytes,
        mtime=p_unr.mtime,
        mtime_ns=p_unr.mtime_ns,
        integrity_fingerprint=p_unr.integrity_fingerprint,
    )

    report = make_report(source_path=tmp_path, photos=(p_keep, p_rej, p_unr))
    preparer = DatasetPreparer(cfg, tmp_path, report)
    decisions = DecisionSnapshot({
        "k.jpg": PhotoStatus.KEPT,
        "r.jpg": PhotoStatus.REJECTED,
        "u.jpg": PhotoStatus.UNUSABLE,
    })
    plan = preparer.build_plan("chantier", decisions)

    progress: list[tuple[int, int, str]] = []
    processed: list[tuple[str, str, str]] = []
    callbacks = PreparationCallbacks(
        on_progress=lambda done, total, label: progress.append((done, total, label)),
        on_file_processed=lambda rel, res, err: processed.append((rel, res, err)),
    )
    summary = preparer.execute(plan, callbacks=callbacks)

    assert check_summary_invariants(summary) == []
    assert summary.is_successful()
    assert summary.is_usable_for_metashape()
    assert summary.renamed_count == 1
    assert summary.moved_count == 2
    assert progress[0] == (0, 3, "r.jpg")
    assert progress[-1] == (3, 3, "Finalisation…")
    assert processed == [
        ("r.jpg", "moved", ""),
        ("u.jpg", "moved", ""),
        ("k.jpg", "renamed", ""),
    ]

    assert (tmp_path / "chantier_01.jpg").read_bytes() == b"keep-bytes"
    assert (tmp_path / "_Rejected" / "r.jpg").read_bytes() == b"rej-bytes"
    assert (tmp_path / "_Rejected" / "Unreadable" / "u.jpg").read_bytes() == b"bad-bytes"

    # Schéma plan v1
    plan_json = json.loads(preparer.plan_path.read_text(encoding="utf-8"))
    assert plan_json["schema_version"] == PLAN_SCHEMA_VERSION == 1
    assert plan_json["integrity_mode"] == "full"
    assert all(len(op) == 9 and op["source_sha256_full"] for op in plan_json["operations"])

    # CSV UTF-8 BOM + 13 colonnes
    raw_csv = preparer.mapping_path.read_bytes()
    assert raw_csv.startswith(b"\xef\xbb\xbf")
    with preparer.mapping_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader)
        rows = list(reader)
    assert tuple(header) == CSV_COLUMNS
    assert len(rows) == 3

    # Schéma manifeste v1 (28 clés au total)
    manifest = json.loads(preparer.manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema_version"] == MANIFEST_SCHEMA_VERSION == 1
    assert len(manifest) == 9
    assert len(manifest["preparation_config"]) == 12
    assert len(manifest["counts"]) == 7

    # Refus de ré-exécuter sans reprise/archivage
    with pytest.raises(PreparationRefusedError, match="existe déjà"):
        preparer.execute(plan)


def test_execute_isolates_io_failures_and_reports_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = default_config()
    p1 = _write_photo(tmp_path, "a.jpg", b"aaa")
    p2 = _write_photo(tmp_path, "b.jpg", b"bbb")
    report = make_report(source_path=tmp_path, photos=(p1, p2))
    preparer = DatasetPreparer(cfg, tmp_path, report)
    plan = preparer.build_plan(
        "site", DecisionSnapshot({"a.jpg": PhotoStatus.KEPT, "b.jpg": PhotoStatus.KEPT})
    )

    real_move = dataset_preparer.move_or_rename
    calls: list[int] = []

    def fail_on_second(source: Path, destination: Path) -> None:
        calls.append(1)
        if len(calls) == 2:
            raise FileOperationError("destination occupée", "failed_other")
        real_move(source, destination)

    monkeypatch.setattr(dataset_preparer, "move_or_rename", fail_on_second)
    progress: list[tuple[int, int, str]] = []
    processed: list[tuple[str, str, str]] = []
    callbacks = PreparationCallbacks(
        on_progress=lambda done, total, label: progress.append((done, total, label)),
        on_file_processed=lambda rel, res, err: processed.append((rel, res, err)),
    )

    summary = preparer.execute(plan, callbacks=callbacks)

    assert check_summary_invariants(summary) == []
    assert not summary.is_successful()
    assert summary.renamed_count == 1
    assert summary.failed_count == 1
    assert summary.operations[1].operation_result == "failed_other"
    assert "destination occupée" in summary.operations[1].operation_error
    assert (tmp_path / "site_01.jpg").read_bytes() == b"aaa"
    assert (tmp_path / "b.jpg").read_bytes() == b"bbb"
    assert progress == [(0, 2, "a.jpg"), (1, 2, "b.jpg"), (2, 2, "Finalisation…")]
    assert processed == [
        ("a.jpg", "renamed", ""),
        ("b.jpg", "failed_other", "destination occupée"),
    ]


def test_execute_syncs_parent_directory_before_journal_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = _write_photo(tmp_path, "a.jpg", b"aaa")
    report = make_report(source_path=tmp_path, photos=(photo,))
    preparer = DatasetPreparer(default_config(), tmp_path, report)
    plan = preparer.build_plan(
        "site", DecisionSnapshot({"a.jpg": PhotoStatus.KEPT})
    )
    events: list[tuple[str, Path]] = []
    real_move = dataset_preparer.move_or_rename

    def spy_move(source: Path, destination: Path) -> None:
        events.append(("move", Path(destination)))
        real_move(source, destination)

    def spy_fsync(path: Path) -> None:
        events.append(("fsync_dir", Path(path)))

    real_append = dataset_preparer.JournalCSV.append

    def spy_append(self, row) -> None:
        events.append(("journal_append", Path(row["source_relative_path"])))
        real_append(self, row)

    monkeypatch.setattr(dataset_preparer, "move_or_rename", spy_move)
    monkeypatch.setattr(dataset_preparer, "fsync_directory", spy_fsync, raising=False)
    monkeypatch.setattr(dataset_preparer.JournalCSV, "append", spy_append)

    summary = preparer.execute(plan)

    assert summary.renamed_count == 1
    move_index = events.index(("move", tmp_path / "site_01.jpg"))
    journal_index = events.index(("journal_append", Path("a.jpg")))
    fsync_indices = [
        index
        for index, (kind, path) in enumerate(events)
        if kind == "fsync_dir" and path == tmp_path
    ]
    assert fsync_indices
    assert move_index < min(fsync_indices) < journal_index


def test_execute_fsyncs_distinct_destination_parent_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rejected = _write_photo(tmp_path, "r.jpg", b"rrr")
    kept = _write_photo(tmp_path, "k.jpg", b"kkk")
    report = make_report(source_path=tmp_path, photos=(rejected, kept))
    preparer = DatasetPreparer(default_config(), tmp_path, report)
    plan = preparer.build_plan(
        "site",
        DecisionSnapshot({
            "r.jpg": PhotoStatus.REJECTED,
            "k.jpg": PhotoStatus.KEPT,
        }),
    )
    synced: list[Path] = []
    monkeypatch.setattr(
        dataset_preparer, "fsync_directory", lambda path: synced.append(Path(path))
    )

    summary = preparer.execute(plan)

    assert summary.moved_count == 1
    assert summary.renamed_count == 1
    relevant = [path for path in synced if path in (tmp_path, tmp_path / "_Rejected")]
    assert relevant[:2] == [tmp_path, tmp_path / "_Rejected"]


def test_execute_cancelled_omits_manifest_and_warns_low_free_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = default_config()
    p1 = _write_photo(tmp_path, "a.jpg", b"aaa")
    p2 = _write_photo(tmp_path, "b.jpg", b"bbb")
    report = make_report(source_path=tmp_path, photos=(p1, p2))
    preparer = DatasetPreparer(cfg, tmp_path, report)
    plan = preparer.build_plan(
        "site", DecisionSnapshot({"a.jpg": PhotoStatus.KEPT, "b.jpg": PhotoStatus.KEPT})
    )

    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=1_000_000, used=999_000, free=1_000),
    )
    errors: list[str] = []
    processed: list[str] = []

    callbacks = PreparationCallbacks(
        on_file_processed=lambda rel, _res, _err: processed.append(rel),
        on_error=errors.append,
    )
    summary = preparer.execute(
        plan, cancel_check=lambda: len(processed) >= 1, callbacks=callbacks
    )

    assert summary.is_cancelled is True
    assert not summary.is_successful()
    assert not preparer.manifest_path.exists()
    assert len(errors) == 1 and "Espace disque faible" in errors[0]
    assert len(read_mapping_rows(preparer.mapping_path)) == 1
    assert (tmp_path / "site_01.jpg").is_file()
    assert (tmp_path / "b.jpg").is_file()


def test_execute_handles_late_source_change_missing_and_collision(
    tmp_path: Path,
) -> None:
    cfg = default_config()
    p1 = _write_photo(tmp_path, "a.jpg", b"original")
    p2 = _write_photo(tmp_path, "b.jpg", b"missing-later")
    p3 = _write_photo(tmp_path, "c.jpg", b"collide-later")
    report = make_report(source_path=tmp_path, photos=(p1, p2, p3))
    preparer = DatasetPreparer(cfg, tmp_path, report)
    plan = preparer.build_plan(
        "site",
        DecisionSnapshot({
            "a.jpg": PhotoStatus.KEPT,
            "b.jpg": PhotoStatus.KEPT,
            "c.jpg": PhotoStatus.KEPT,
        }),
    )

    # Mutations entre build_plan() et execute()
    (tmp_path / "a.jpg").write_bytes(b"modified-content")
    (tmp_path / "b.jpg").unlink()
    (tmp_path / "site_03.jpg").write_bytes(b"occupant-tardif")

    summary = preparer.execute(plan)
    assert check_summary_invariants(summary) == []
    assert not summary.is_successful()
    assert summary.skipped_count == 3
    by_src = {op.source_relative_path: op.operation_result for op in summary.operations}
    assert by_src == {
        "a.jpg": "skipped_source_changed",
        "b.jpg": "skipped_source_missing",
        "c.jpg": "skipped_collision",
    }
    assert (tmp_path / "a.jpg").read_bytes() == b"modified-content"
    assert (tmp_path / "c.jpg").read_bytes() == b"collide-later"
    assert (tmp_path / "site_03.jpg").read_bytes() == b"occupant-tardif"


def test_execute_detects_same_size_same_mtime_content_substitution(
    tmp_path: Path,
) -> None:
    photo = _write_photo(tmp_path, "a.jpg", b"abcdefgh")
    report = make_report(source_path=tmp_path, photos=(photo,))
    preparer = DatasetPreparer(default_config(), tmp_path, report)
    plan = preparer.build_plan(
        "site", DecisionSnapshot({"a.jpg": PhotoStatus.KEPT})
    )
    source = tmp_path / "a.jpg"
    stat = source.stat()
    source.write_bytes(b"abcdEfgh")
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    summary = preparer.execute(plan)

    assert summary.operations[0].operation_result == "skipped_source_changed"
    assert not summary.is_successful()
    assert source.read_bytes() == b"abcdEfgh"
    assert not (tmp_path / "site_01.jpg").exists()


def test_execute_full_detects_central_substitution_invisible_to_partial_fingerprint(
    tmp_path: Path,
) -> None:
    cfg = default_config()
    cfg["preparation"]["integrity_mode"] = "full"
    head = b"H" * 4096
    tail = b"T" * 4096
    original = head + (b"X" * 2048) + tail
    tampered = head + (b"Y" * 2048) + tail
    photo = _write_photo(tmp_path, "big.jpg", original)
    report = make_report(source_path=tmp_path, photos=(photo,))
    builder = DatasetPreparer(cfg, tmp_path, report)
    plan = builder.build_plan(
        "site", DecisionSnapshot({"big.jpg": PhotoStatus.KEPT})
    )
    executor = DatasetPreparer(default_config(), tmp_path, report)
    source = tmp_path / "big.jpg"
    stat = source.stat()
    source.write_bytes(tampered)
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    summary = executor.execute(plan)

    assert summary.operations[0].operation_result == "skipped_source_changed"
    assert not summary.is_successful()
    assert source.read_bytes() == tampered
    assert not (tmp_path / "site_01.jpg").exists()


# ---------------------------------------------------------------------------
# load_plan, read_mapping_rows & resume
# ---------------------------------------------------------------------------


def test_load_plan_and_mapping_reject_corrupted_or_unsafe_files(tmp_path: Path) -> None:
    cfg = default_config()
    p1 = _write_photo(tmp_path, "a.jpg", b"aaa")
    preparer = DatasetPreparer(cfg, tmp_path, make_report(source_path=tmp_path, photos=(p1,)))
    plan = preparer.build_plan("site", DecisionSnapshot({"a.jpg": PhotoStatus.KEPT}))

    # 1. Plan absent
    with pytest.raises(PreparationRefusedError, match="introuvable"):
        preparer.load_plan()

    (tmp_path / "_prep").mkdir()

    # 2. JSON invalide et racine non-objet
    preparer.plan_path.write_text("{pas du json", encoding="utf-8")
    with pytest.raises(PreparationRefusedError, match="illisible"):
        preparer.load_plan()

    preparer.plan_path.write_text("[]", encoding="utf-8")
    with pytest.raises(PreparationRefusedError, match="objet JSON attendu"):
        preparer.load_plan()

    def write_mutated(mutator):
        payload = plan.to_json()
        mutator(payload)
        preparer.plan_path.write_text(json.dumps(payload), encoding="utf-8")

    # 3. Mauvais schema_version / operations non liste / mode inconnu / algorithme absent
    write_mutated(lambda d: d.update(schema_version=2))
    with pytest.raises(PreparationRefusedError, match="schéma"):
        preparer.load_plan()

    write_mutated(lambda d: d.update(operations={}))
    with pytest.raises(PreparationRefusedError, match="operations"):
        preparer.load_plan()

    write_mutated(lambda d: d.update(integrity_mode="magic"))
    with pytest.raises(PreparationRefusedError, match="mode d'intégrité"):
        preparer.load_plan()

    write_mutated(lambda d: d.pop("integrity_fingerprint_algorithm"))
    with pytest.raises(PreparationRefusedError, match="algorithme"):
        preparer.load_plan()

    # 4. Opération invalide (statut inconnu, chemin d'évasion) & mode full sans SHA-256
    write_mutated(lambda d: d["operations"][0].update(status="Pending"))
    with pytest.raises(PreparationRefusedError, match="opération n°1 invalide"):
        preparer.load_plan()

    write_mutated(lambda d: d["operations"][0].update(destination_relative_path="../evil.jpg"))
    with pytest.raises(PreparationRefusedError, match="invalide"):
        preparer.load_plan()

    write_mutated(lambda d: d.update(integrity_mode="full"))
    with pytest.raises(PreparationRefusedError, match="SHA-256"):
        preparer.load_plan()

    # 5. CSV invalides (en-tête inattendu, ligne mal formée, champ numérique invalide à la reprise)
    assert read_mapping_rows(tmp_path / "absent.csv") == []

    preparer.mapping_path.write_text("a,b\n1,2\n", encoding="utf-8")
    assert preparer.precheck().rename_mapping_readable is False
    with pytest.raises(PreparationRefusedError, match="en-tête inattendu"):
        read_mapping_rows(preparer.mapping_path)

    preparer.mapping_path.write_text(",".join(CSV_COLUMNS) + "\na,b\n", encoding="utf-8")
    assert preparer.precheck().rename_mapping_readable is False
    with pytest.raises(PreparationRefusedError, match="mal formée"):
        read_mapping_rows(preparer.mapping_path)

    # Plan sain + CSV contenant une valeur numérique invalide -> refus à la reprise
    preparer.plan_path.write_text(json.dumps(plan.to_json()), encoding="utf-8")
    bad_row = [
        "2026-01-01",
        "Accepted",
        "a.jpg",
        "a.jpg",
        "abc",
        "1",
        "",
        "",
        "",
        "site_01.jpg",
        "site_01.jpg",
        "renamed",
        "",
    ]
    preparer.mapping_path.write_text(
        ",".join(CSV_COLUMNS) + "\n" + ",".join(bad_row) + "\n",
        encoding="utf-8-sig",
    )
    with pytest.raises(PreparationRefusedError, match="valeur numérique invalide"):
        preparer.resume()


def test_discard_torn_tail_streams_tail_without_full_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rename_mapping.csv"
    header = ("\ufeff" + ",".join(CSV_COLUMNS) + "\r\n").encode("utf-8")
    complete_row = (
        b"2026,Accepted,a.jpg,a.jpg,3,1,,,,site_01.jpg,site_01.jpg,renamed,\r\n"
    )
    path.write_bytes(header + complete_row * 2000 + b"2026,Accepted,b.jpg,coupe")
    real_read_bytes = Path.read_bytes

    def fail_read_bytes(self: Path) -> bytes:
        raise AssertionError("lecture intégrale interdite")

    monkeypatch.setattr(Path, "read_bytes", fail_read_bytes)
    journal = JournalCSV(path)
    journal.open_for_append()
    journal.close()
    data = real_read_bytes(path)
    assert data.endswith(complete_row)
    assert not data.endswith(b"coupe")


def test_read_mapping_rows_streams_without_read_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rename_mapping.csv"
    header = ("\ufeff" + ",".join(CSV_COLUMNS) + "\r\n").encode("utf-8")
    row = b"2026,Accepted,a.jpg,a.jpg,3,1,,,,site_01.jpg,site_01.jpg,renamed,\r\n"
    path.write_bytes(header + row)

    def fail_read_bytes(self: Path) -> bytes:
        raise AssertionError("lecture intégrale interdite")

    monkeypatch.setattr(Path, "read_bytes", fail_read_bytes)
    rows = read_mapping_rows(path)
    assert len(rows) == 1
    assert rows[0]["operation_result"] == "renamed"


def test_read_mapping_rows_rejects_malformed_csv_quoting_strictly(
    tmp_path: Path,
) -> None:
    path = tmp_path / "rename_mapping.csv"
    row = [
        "2026",
        '"Accepted"x',
        "a.jpg",
        "a.jpg",
        "3",
        "1",
        "",
        "",
        "",
        "site_01.jpg",
        "site_01.jpg",
        "renamed",
        "",
    ]
    path.write_bytes(
        ("\ufeff" + ",".join(CSV_COLUMNS) + "\r\n" + ",".join(row) + "\r\n").encode(
            "utf-8"
        )
    )
    with pytest.raises(PreparationRefusedError, match="illisible"):
        read_mapping_rows(path)


def test_precheck_validates_mapping_without_read_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = _write_photo(tmp_path, "a.jpg", b"aaa")
    report = make_report(source_path=tmp_path, photos=(photo,))
    preparer = DatasetPreparer(default_config(), tmp_path, report)
    rejected = tmp_path / "_Rejected"
    rejected.mkdir()
    (rejected / "old.jpg").write_bytes(b"old")
    preparer.mapping_path.parent.mkdir(parents=True)
    preparer.mapping_path.write_bytes(
        ("\ufeff" + ",".join(CSV_COLUMNS) + "\r\n").encode("utf-8")
    )

    def fail_read_bytes(self: Path) -> bytes:
        raise AssertionError("lecture intégrale interdite")

    monkeypatch.setattr(Path, "read_bytes", fail_read_bytes)
    precheck = preparer.precheck()
    assert precheck.rename_mapping_readable is True


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("destination_relative_path", "evil.jpg"),
        ("destination_name", "evil.jpg"),
        ("status", "Rejected"),
        ("source_size_bytes", "999"),
        ("source_integrity_fingerprint", "0" * 64),
    ],
)
def test_resume_rejects_csv_row_inconsistent_with_plan(
    tmp_path: Path, field: str, value: str
) -> None:
    photo = _write_photo(tmp_path, "a.jpg", b"aaa")
    report = make_report(source_path=tmp_path, photos=(photo,))
    preparer = DatasetPreparer(default_config(), tmp_path, report)
    plan = preparer.build_plan(
        "site", DecisionSnapshot({"a.jpg": PhotoStatus.KEPT})
    )
    summary = preparer.execute(plan)
    assert summary.renamed_count == 1

    _rewrite_first_mapping_row(preparer, **{field: value})

    with pytest.raises(PreparationRefusedError, match="plan"):
        preparer.resume()


@pytest.mark.parametrize("bad_result", ["failed_bogus", "skipped_bogus"])
def test_resume_rejects_unknown_operation_result_prefix(
    tmp_path: Path, bad_result: str
) -> None:
    photo = _write_photo(tmp_path, "a.jpg", b"aaa")
    report = make_report(source_path=tmp_path, photos=(photo,))
    preparer = DatasetPreparer(default_config(), tmp_path, report)
    plan = preparer.build_plan(
        "site", DecisionSnapshot({"a.jpg": PhotoStatus.KEPT})
    )
    summary = preparer.execute(plan)
    assert summary.renamed_count == 1

    _rewrite_first_mapping_row(preparer, operation_result=bad_result)

    with pytest.raises(PreparationRefusedError, match="résultat d'opération inconnu"):
        preparer.resume()


def test_resume_recovers_torn_utf8_csv_line_and_interrupted_rename(
    tmp_path: Path,
) -> None:
    cfg = default_config()
    p1 = _write_photo(tmp_path, "a.jpg", b"content-a")
    p2 = _write_photo(tmp_path, "b.jpg", b"content-b")
    p3 = _write_photo(tmp_path, "c.jpg", b"content-c")
    report = make_report(source_path=tmp_path, photos=(p1, p2, p3))
    preparer = DatasetPreparer(cfg, tmp_path, report)
    plan = preparer.build_plan(
        "site",
        DecisionSnapshot({
            "a.jpg": PhotoStatus.KEPT,
            "b.jpg": PhotoStatus.KEPT,
            "c.jpg": PhotoStatus.KEPT,
        }),
    )

    # Interruption après a.jpg, puis b.jpg renommé sur disque mais coupé en plein UTF-8 dans le CSV.
    preparer.execute(plan, cancel_check=lambda: (tmp_path / "site_01.jpg").exists())
    (tmp_path / "b.jpg").rename(tmp_path / "site_02.jpg")
    # Simule une écriture interrompue au milieu du caractère UTF-8 « é » (0xc3 0xa9)
    raw = preparer.mapping_path.read_bytes()
    preparer.mapping_path.write_bytes(raw + b"2026-01-01,Accepted,b.jpg,coupe\xc3")

    assert preparer.precheck().resume_possible is True
    resumed = preparer.resume()

    assert check_summary_invariants(resumed) == []
    assert resumed.is_resume is True
    assert resumed.is_successful()
    assert resumed.renamed_count == 3
    assert (tmp_path / "site_01.jpg").read_bytes() == b"content-a"
    assert (tmp_path / "site_02.jpg").read_bytes() == b"content-b"
    assert (tmp_path / "site_03.jpg").read_bytes() == b"content-c"
    assert preparer.manifest_path.is_file()

    # Reprise idempotente après achèvement : aucune ligne ajoutée au CSV
    rows_before = read_mapping_rows(preparer.mapping_path)
    resumed_again = preparer.resume()
    assert resumed_again.is_resume is True
    assert resumed_again.is_successful()
    assert resumed_again.renamed_count == 3
    assert read_mapping_rows(preparer.mapping_path) == rows_before


def test_resume_rejects_substitution_after_interruption_before_csv_append(
    tmp_path: Path,
) -> None:
    photo = _write_photo(tmp_path, "a.jpg", b"aaa")
    report = make_report(source_path=tmp_path, photos=(photo,))
    preparer = DatasetPreparer(default_config(), tmp_path, report)
    plan = preparer.build_plan(
        "site", DecisionSnapshot({"a.jpg": PhotoStatus.KEPT})
    )

    # Plan et en-tête CSV créés, mais aucune opération jouée ni journalisée.
    preparer.execute(plan, cancel_check=lambda: True)
    destination = tmp_path / "site_01.jpg"
    (tmp_path / "a.jpg").rename(destination)

    # Simule une interruption après le renommage puis une substitution à taille
    # et mtime_ns identiques : seule l'empreinte permet de détecter l'étranger.
    stat = destination.stat()
    destination.write_bytes(b"bbb")
    os.utime(destination, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    resumed = preparer.resume()

    assert len(resumed.operations) == 1
    operation = resumed.operations[0]
    assert operation.operation_result == "skipped_destination_mismatch"
    assert not resumed.is_successful()
    assert not resumed.is_usable_for_metashape()
    assert destination.read_bytes() == b"bbb"
    assert not (tmp_path / "a.jpg").exists()


def test_resume_uses_plan_integrity_mode_full_and_detects_substituted_destination(
    tmp_path: Path,
) -> None:
    cfg_full = default_config()
    cfg_full["preparation"]["integrity_mode"] = "full"

    # Fichier > 8192 octets : même taille, mêmes 4 Ko tête et 4 Ko queue, contenu central différent.
    head = b"H" * 4096
    tail = b"T" * 4096
    orig_body = head + (b"X" * 2048) + tail
    tampered_body = head + (b"Y" * 2048) + tail

    p1 = _write_photo(tmp_path, "big.jpg", orig_body)
    p2 = _write_photo(tmp_path, "next.jpg", b"small")
    report = make_report(source_path=tmp_path, photos=(p1, p2))
    preparer_full = DatasetPreparer(cfg_full, tmp_path, report)
    plan = preparer_full.build_plan(
        "site",
        DecisionSnapshot({"big.jpg": PhotoStatus.KEPT, "next.jpg": PhotoStatus.KEPT}),
    )

    preparer_full.execute(plan, cancel_check=lambda: (tmp_path / "site_01.jpg").exists())
    # Substitue les octets centraux de site_01.jpg en conservant taille et mtime_ns identiques !
    dest = tmp_path / "site_01.jpg"
    st = dest.stat()
    dest.write_bytes(tampered_body)
    os.utime(dest, ns=(st.st_atime_ns, st.st_mtime_ns))

    # Même si la config courante demande "partial", resume() DOIT appliquer le mode "full" du plan.
    cfg_partial = default_config()
    cfg_partial["preparation"]["integrity_mode"] = "partial"
    preparer_partial = DatasetPreparer(cfg_partial, tmp_path, report)
    resumed = preparer_partial.resume()

    assert not resumed.is_successful()
    by_src = {op.source_relative_path: op for op in resumed.operations}
    assert by_src["big.jpg"].operation_result == "skipped_destination_mismatch"
    assert by_src["next.jpg"].operation_result == "renamed"


def test_resume_does_not_replay_already_failed_or_skipped_rows_and_handles_cancel(
    tmp_path: Path,
) -> None:
    cfg = default_config()
    p1 = _write_photo(tmp_path, "a.jpg", b"original")
    p2 = _write_photo(tmp_path, "b.jpg", b"bbb")
    report = make_report(source_path=tmp_path, photos=(p1, p2))
    preparer = DatasetPreparer(cfg, tmp_path, report)
    plan = preparer.build_plan(
        "site",
        DecisionSnapshot({"a.jpg": PhotoStatus.KEPT, "b.jpg": PhotoStatus.KEPT}),
    )

    # Mutation de a.jpg avant execute(), annulation avant b.jpg
    (tmp_path / "a.jpg").write_bytes(b"changed")
    done_files: list[str] = []
    preparer.execute(
        plan,
        cancel_check=lambda: len(done_files) >= 1,
        callbacks=PreparationCallbacks(on_file_processed=lambda rel, *_: done_files.append(rel)),
    )
    rows_before = read_mapping_rows(preparer.mapping_path)
    assert len(rows_before) == 1
    assert rows_before[0]["operation_result"] == "skipped_source_changed"

    # Reprise annulée avant b.jpg : n'écrit pas le manifeste
    cancelled_resume = preparer.resume(cancel_check=lambda: True)
    assert cancelled_resume.is_cancelled is True
    assert not preparer.manifest_path.exists()

    # Reprise complète : a.jpg n'est pas rejoué, b.jpg est renommé
    resumed = preparer.resume()
    rows_after = read_mapping_rows(preparer.mapping_path)
    assert [r["source_relative_path"] for r in rows_after] == ["a.jpg", "b.jpg"]
    assert resumed.skipped_count == 1
    assert resumed.renamed_count == 1
    assert preparer.manifest_path.is_file()


def test_resume_records_missing_source_and_destination_collision(
    tmp_path: Path,
) -> None:
    cfg = default_config()
    p1 = _write_photo(tmp_path, "a.jpg", b"aaa")
    p2 = _write_photo(tmp_path, "b.jpg", b"bbb")
    report = make_report(source_path=tmp_path, photos=(p1, p2))
    preparer = DatasetPreparer(cfg, tmp_path, report)
    plan = preparer.build_plan(
        "site",
        DecisionSnapshot({"a.jpg": PhotoStatus.KEPT, "b.jpg": PhotoStatus.KEPT}),
    )

    # Annulation immédiate avant la 1re opération
    preparer.execute(plan, cancel_check=lambda: True)
    (tmp_path / "a.jpg").unlink()
    (tmp_path / "site_02.jpg").write_bytes(b"occupant")

    resumed = preparer.resume()
    assert check_summary_invariants(resumed) == []
    by_src = {op.source_relative_path: op.operation_result for op in resumed.operations}
    assert by_src == {
        "a.jpg": "skipped_source_missing",
        "b.jpg": "skipped_collision",
    }
    assert (tmp_path / "b.jpg").read_bytes() == b"bbb"
    assert (tmp_path / "site_02.jpg").read_bytes() == b"occupant"


def test_execute_revalidates_direct_plan_and_source_path(tmp_path: Path) -> None:
    photo = _write_photo(tmp_path, "a.jpg", b"aaa")
    report = make_report(source_path=tmp_path, photos=(photo,))
    preparer = DatasetPreparer(default_config(), tmp_path, report)
    plan = preparer.build_plan(
        "site", DecisionSnapshot({"a.jpg": PhotoStatus.KEPT})
    )
    invalid = replace(
        plan,
        operations=(
            replace(plan.operations[0], source_relative_path="../escape.jpg"),
        ),
    )

    with pytest.raises(PreparationRefusedError):
        preparer.execute(invalid)
    assert not preparer.plan_path.exists()

    mismatched = replace(plan, source_path=tmp_path.parent)
    with pytest.raises(PreparationRefusedError, match="source_path"):
        preparer.execute(mismatched)
    assert not preparer.plan_path.exists()
    assert (tmp_path / "a.jpg").read_bytes() == b"aaa"


def test_execute_refuses_reparse_artifact_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = _write_photo(tmp_path, "a.jpg", b"aaa")
    report = make_report(source_path=tmp_path, photos=(photo,))
    preparer = DatasetPreparer(default_config(), tmp_path, report)
    plan = preparer.build_plan(
        "site", DecisionSnapshot({"a.jpg": PhotoStatus.KEPT})
    )
    preparer.mapping_path.parent.mkdir(parents=True)
    preparer.mapping_path.write_bytes(b"journal existant")
    marked = preparer.mapping_path
    real_lstat = file_operations.os.lstat

    def fake_lstat(path):
        if Path(path) == marked:
            return SimpleNamespace(
                st_mode=0,
                st_file_attributes=file_operations._REPARSE_POINT_ATTRIBUTE,
            )
        return real_lstat(path)

    monkeypatch.setattr(file_operations.os, "lstat", fake_lstat)
    with pytest.raises(PreparationRefusedError, match="reparse point"):
        preparer.execute(plan)

    assert not preparer.plan_path.exists()
    assert preparer.mapping_path.read_bytes() == b"journal existant"


def test_resume_refuses_reparse_mapping_without_rewriting_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = _write_photo(tmp_path, "a.jpg", b"aaa")
    report = make_report(source_path=tmp_path, photos=(photo,))
    preparer = DatasetPreparer(default_config(), tmp_path, report)
    plan = preparer.build_plan(
        "site", DecisionSnapshot({"a.jpg": PhotoStatus.KEPT})
    )
    preparer.execute(plan, cancel_check=lambda: True)
    original = preparer.mapping_path.read_bytes()
    marked = preparer.mapping_path
    real_lstat = file_operations.os.lstat

    def fake_lstat(path):
        if Path(path) == marked:
            return SimpleNamespace(
                st_mode=0,
                st_file_attributes=file_operations._REPARSE_POINT_ATTRIBUTE,
            )
        return real_lstat(path)

    monkeypatch.setattr(file_operations.os, "lstat", fake_lstat)
    with pytest.raises(PreparationRefusedError, match="reparse point"):
        preparer.resume()

    assert preparer.mapping_path.read_bytes() == original


def test_move_rechecks_reparse_point_after_destination_directory_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = _write_photo(tmp_path, "a.jpg", b"aaa")
    other = _write_photo(tmp_path, "b.jpg", b"bbb")
    report = make_report(source_path=tmp_path, photos=(photo, other))
    preparer = DatasetPreparer(default_config(), tmp_path, report)
    plan = preparer.build_plan(
        "site",
        DecisionSnapshot({
            "a.jpg": PhotoStatus.REJECTED,
            "b.jpg": PhotoStatus.KEPT,
        }),
    )
    source = tmp_path / "a.jpg"
    marked = {"enabled": False}
    real_lstat = file_operations.os.lstat

    def fake_lstat(path):
        if marked["enabled"] and Path(path) == source:
            return SimpleNamespace(
                st_mode=0,
                st_file_attributes=file_operations._REPARSE_POINT_ATTRIBUTE,
            )
        return real_lstat(path)

    real_ensure = dataset_preparer.ensure_directory

    def ensure_and_mark(path: Path) -> None:
        real_ensure(path)
        if path == tmp_path / "_Rejected":
            marked["enabled"] = True

    monkeypatch.setattr(file_operations.os, "lstat", fake_lstat)
    monkeypatch.setattr(dataset_preparer, "ensure_directory", ensure_and_mark)
    summary = preparer.execute(plan)

    assert summary.operations[0].operation_result == "failed_io"
    assert "reparse point" in (summary.operations[0].operation_error or "")
    assert source.read_bytes() == b"aaa"
    assert not (tmp_path / "_Rejected" / "a.jpg").exists()


# ---------------------------------------------------------------------------
# Verrou interprocessus et création exclusive des artefacts
# ---------------------------------------------------------------------------


def test_operation_lock_is_exclusive_reentrant_and_released(tmp_path: Path) -> None:
    source = tmp_path / "dataset"
    source.mkdir()
    report = make_report(source_path=source)
    first = DatasetPreparer(default_config(), source, report)
    second = DatasetPreparer(default_config(), source, report)

    with first.operation_lock():
        with first.operation_lock():
            pass
        with pytest.raises(PreparationRefusedError, match="autre opération"), second.operation_lock():
            pass

    lock_path = dataset_preparer._dataset_lock_path(source)
    assert lock_path.is_file()
    assert not lock_path.is_relative_to(source)
    assert list(source.iterdir()) == []

    with second.operation_lock():
        pass
    with pytest.raises(RuntimeError, match="sortie de test"), first.operation_lock():
        raise RuntimeError("sortie de test")
    with second.operation_lock():
        pass


def test_operation_lock_cannot_be_placed_inside_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "dataset"
    source.mkdir()
    preparer = DatasetPreparer(
        default_config(), source, make_report(source_path=source)
    )
    monkeypatch.setattr(
        dataset_preparer, "_lock_base_dir", lambda: source / "state"
    )

    with pytest.raises(PreparationRefusedError, match="dans le dataset"), preparer.operation_lock():
        pass


def test_public_operations_refuse_second_holder_before_writing(tmp_path: Path) -> None:
    photo = _write_photo(tmp_path, "a.jpg", b"aaa")
    report = make_report(source_path=tmp_path, photos=(photo,))
    preparer = DatasetPreparer(default_config(), tmp_path, report)
    other = DatasetPreparer(default_config(), tmp_path, report)
    plan = preparer.build_plan(
        "site", DecisionSnapshot({"a.jpg": PhotoStatus.KEPT})
    )

    with other.operation_lock():
        with pytest.raises(PreparationRefusedError, match="autre opération"):
            preparer.execute(plan)
        with pytest.raises(PreparationRefusedError, match="autre opération"):
            preparer.resume()
        with pytest.raises(PreparationRefusedError, match="autre opération"):
            preparer.archive_artifacts()

    assert not preparer.plan_path.exists()
    assert not preparer.mapping_path.exists()
    assert (tmp_path / "a.jpg").read_bytes() == b"aaa"


def test_journal_create_is_exclusive(tmp_path: Path) -> None:
    path = tmp_path / "rename_mapping.csv"
    path.write_bytes(b"journal autre run")
    journal = JournalCSV(path)

    try:
        with pytest.raises(FileExistsError):
            journal.create()
    finally:
        journal.close()

    assert path.read_bytes() == b"journal autre run"


def test_execute_does_not_replace_preexisting_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = _write_photo(tmp_path, "a.jpg", b"aaa")
    report = make_report(source_path=tmp_path, photos=(photo,))
    preparer = DatasetPreparer(default_config(), tmp_path, report)
    plan = preparer.build_plan(
        "site", DecisionSnapshot({"a.jpg": PhotoStatus.KEPT})
    )
    preparer.plan_path.parent.mkdir(parents=True)
    preparer.plan_path.write_bytes(b"plan autre run")
    monkeypatch.setattr(preparer, "_refuse_if_artifacts_exist", lambda: None)

    with pytest.raises(FileExistsError):
        preparer.execute(plan)

    assert preparer.plan_path.read_bytes() == b"plan autre run"


def test_journal_failure_removes_only_plan_owned_by_current_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = _write_photo(tmp_path, "a.jpg", b"aaa")
    report = make_report(source_path=tmp_path, photos=(photo,))
    preparer = DatasetPreparer(default_config(), tmp_path, report)
    plan = preparer.build_plan(
        "site", DecisionSnapshot({"a.jpg": PhotoStatus.KEPT})
    )
    original_write_plan = preparer._write_plan

    def write_plan_then_create_competing_mapping(plan_to_write) -> None:
        original_write_plan(plan_to_write)
        preparer.mapping_path.write_bytes(b"journal autre run")

    monkeypatch.setattr(
        preparer, "_write_plan", write_plan_then_create_competing_mapping
    )

    with pytest.raises(FileExistsError):
        preparer.execute(plan)

    assert not preparer.plan_path.exists()
    assert preparer.mapping_path.read_bytes() == b"journal autre run"
    assert (tmp_path / "a.jpg").read_bytes() == b"aaa"


# ---------------------------------------------------------------------------
# archive_artifacts & check_summary_invariants
# ---------------------------------------------------------------------------


def test_archive_artifacts_empty_normal_and_nested_prep_dir(tmp_path: Path) -> None:
    cfg = default_config()
    p1 = _write_photo(tmp_path, "a.jpg", b"aaa")
    preparer = DatasetPreparer(cfg, tmp_path, make_report(source_path=tmp_path, photos=(p1,)))

    # Aucun artefact à archiver -> tuple vide
    assert preparer.archive_artifacts() == ()

    (tmp_path / "_Rejected" / "Unreadable").mkdir(parents=True)
    (tmp_path / "_Rejected" / "old.jpg").write_bytes(b"old")
    (tmp_path / "_prep").mkdir()
    (tmp_path / "_prep" / "rename_mapping.csv").write_text("csv", encoding="utf-8")

    archived = preparer.archive_artifacts()
    assert len(archived) == 2
    assert any(name.startswith("_Rejected_") for name in archived)
    assert any(name.startswith("_prep_") for name in archived)
    assert (tmp_path / "_Rejected").is_dir()
    assert (tmp_path / "_Rejected" / "Unreadable").is_dir()
    assert (tmp_path / "_prep").is_dir()
    assert not (tmp_path / "_Rejected" / "old.jpg").exists()
    assert not (tmp_path / "_prep" / "rename_mapping.csv").exists()

    # Sous-dossier imbriqué refusé à l'archivage
    cfg_nested = default_config()
    cfg_nested["preparation"]["prep_dir"] = "sub/_prep"
    (tmp_path / "sub" / "_prep").mkdir(parents=True)
    prep_nested = DatasetPreparer(
        cfg_nested, tmp_path, make_report(source_path=tmp_path, photos=(p1,))
    )
    with pytest.raises(PreparationRefusedError, match="imbriqué"):
        prep_nested.archive_artifacts()


def test_execute_stat_permission_error_is_failed_io_not_source_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = _write_photo(tmp_path, "a.jpg", b"aaa")
    report = make_report(source_path=tmp_path, photos=(photo,))
    preparer = DatasetPreparer(default_config(), tmp_path, report)
    plan = preparer.build_plan(
        "site", DecisionSnapshot({"a.jpg": PhotoStatus.KEPT})
    )
    target = tmp_path / "a.jpg"
    real_stat = os.stat

    def fake_stat(path, *args, **kwargs):
        if Path(path) == target:
            raise PermissionError("accès refusé")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(dataset_preparer.os, "stat", fake_stat)
    summary = preparer.execute(plan)

    assert summary.operations[0].operation_result == "failed_io"
    assert "accès impossible" in (summary.operations[0].operation_error or "").lower()
    assert target.read_bytes() == b"aaa"


def test_preflight_stat_permission_error_is_not_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = _write_photo(tmp_path, "a.jpg", b"aaa")
    report = make_report(source_path=tmp_path, photos=(photo,))
    preparer = DatasetPreparer(default_config(), tmp_path, report)
    target = tmp_path / "a.jpg"
    real_stat = os.stat

    def fake_stat(path, *args, **kwargs):
        if Path(path) == target:
            raise PermissionError("accès refusé")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(dataset_preparer.os, "stat", fake_stat)
    plan = preparer.build_plan(
        "site", DecisionSnapshot({"a.jpg": PhotoStatus.KEPT})
    )

    operation = plan.operations[0]
    assert operation.preflight_result == "failed_io"
    assert "accès impossible" in (operation.preflight_error or "").lower()


def test_check_summary_invariants_detects_all_violations() -> None:
    # Une opération en échec portant un operation_error est valide
    valid = make_preparation_summary(
        operations=(
            make_operation("a.jpg", "Accepted", "failed_io", operation_error="disque plein"),
        )
    )
    assert check_summary_invariants(valid) == []

    # Toutes les violations d'invariants combinées
    broken = make_preparation_summary(
        accepted_count=0,
        rejected_count=0,
        unreadable_count=0,
        renamed_count=1,
        moved_count=1,
        failed_count=0,
        skipped_count=0,
        operations=(
            make_operation(
                "a.jpg",
                "Accepted",
                "renamed",
                operation_error="erreur parasite",
            ),
        ),
        archived_dirs=("_prep_old",),
    )
    # Le modèle interdit is_resume=True avec archived_dirs non vide ; on force le champ
    # pour vérifier aussi ce garde-fou dans check_summary_invariants().
    object.__setattr__(broken, "is_resume", True)

    violations = check_summary_invariants(broken)
    assert "la somme des statuts != nombre d'opérations" in violations
    assert "la somme des issues != nombre d'opérations" in violations
    assert "renamed_count > accepted_count" in violations
    assert "moved_count > rejected_count + unreadable_count" in violations
    assert "operation_error sans issue failed_/skipped_ : a.jpg" in violations
    assert "is_resume avec archived_dirs non vide" in violations


# ---------------------------------------------------------------------------
# build_plan : parallélisme borné du précontrôle
# ---------------------------------------------------------------------------


def _build_mixed_preflight_dataset(tmp_path: Path):
    """Crée 40 fichiers réels couvrant tous les cas de précontrôle et de statuts."""
    photos = []
    statuses: dict[str, PhotoStatus] = {}
    base_dt = datetime(2026, 5, 1, 10, 0, 0, tzinfo=UTC)
    for index in range(40):
        name = f"IMG_{index:04d}.jpg"
        path = tmp_path / name
        payload = f"photo-{index}-".encode("ascii") + bytes([index]) * (
            1024 * (index % 5 + 1)
        )
        photo = _write_photo(tmp_path, name, payload)
        if index < 22:
            status = PhotoStatus.KEPT
            photo = replace(
                photo, datetime_original=base_dt if index % 3 else None
            )
        elif index < 29:
            status = PhotoStatus.REJECTED
        elif index < 33:
            status = PhotoStatus.UNUSABLE
            photo = replace(
                photo,
                read_result=ReadResult.UNREADABLE,
                read_error="illisible",
                integrity_fingerprint=None,
            )
        elif index == 33:
            # Rejetée mais illisible sur disque : déplacée vers _Rejected/Unreadable.
            status = PhotoStatus.REJECTED
            photo = replace(
                photo,
                read_result=ReadResult.UNREADABLE,
                read_error="illisible",
            )
        elif index in (34, 35):
            # Conservée mais modifiée après l'analyse (précontrôle non « ready »).
            status = PhotoStatus.KEPT
            with path.open("ab") as fh:
                fh.write(b"modified-after-analysis")
        elif index in (36, 37):
            status = PhotoStatus.REJECTED
            path.unlink()
        else:
            status = PhotoStatus.UNUSABLE
            photo = replace(
                photo,
                read_result=ReadResult.UNREADABLE,
                read_error="illisible",
            )
            with path.open("ab") as fh:
                fh.write(b"modified-unusable")
        photos.append(photo)
        statuses[name] = status
    report = make_report(source_path=tmp_path, photos=tuple(photos))
    return report, DecisionSnapshot(statuses)


@pytest.mark.parametrize("keep_names", [False, True])
def test_build_plan_parallel_preflight_matches_sequential_plan(
    tmp_path: Path, keep_names: bool
) -> None:
    report, decisions = _build_mixed_preflight_dataset(tmp_path)

    cfg_seq = default_config()
    cfg_seq["analysis"]["io_workers"] = 8
    cfg_seq["analysis"]["max_workers"] = 1
    plan_seq = DatasetPreparer(cfg_seq, tmp_path, report).build_plan(
        "site", decisions, keep_names=keep_names
    )

    cfg_par = default_config()
    cfg_par["analysis"]["io_workers"] = 8
    cfg_par["analysis"]["max_workers"] = 8
    plan_par = DatasetPreparer(cfg_par, tmp_path, report).build_plan(
        "site", decisions, keep_names=keep_names
    )

    assert plan_par.dataset_name == plan_seq.dataset_name == "site"
    assert plan_par.integrity_mode == plan_seq.integrity_mode == "partial"
    assert plan_par.source_path == plan_seq.source_path == tmp_path
    assert plan_par.operations == plan_seq.operations
    assert len(plan_par.operations) > 0
    assert {
        "ready",
        "failed_io",
        "skipped_source_changed",
        "skipped_integrity_unavailable",
    } <= {op.preflight_result for op in plan_par.operations}


def test_build_plan_preflight_runs_concurrently_with_io_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, decisions = _build_mixed_preflight_dataset(tmp_path)
    real_fingerprint = dataset_preparer.compute_integrity_fingerprint
    lock = threading.Lock()
    state = {"active": 0, "max_active": 0, "calls": 0}

    def tracked_fingerprint(path):
        with lock:
            state["active"] += 1
            state["calls"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
        try:
            time.sleep(0.02)
            return real_fingerprint(path)
        finally:
            with lock:
                state["active"] -= 1

    monkeypatch.setattr(
        dataset_preparer, "compute_integrity_fingerprint", tracked_fingerprint
    )

    cfg_serial = default_config()
    cfg_serial["analysis"]["io_workers"] = 8
    cfg_serial["analysis"]["max_workers"] = 1
    DatasetPreparer(cfg_serial, tmp_path, report).build_plan("site", decisions)
    serial_max_active = state["max_active"]
    serial_calls = state["calls"]

    state["max_active"] = 0
    state["calls"] = 0
    cfg_parallel = default_config()
    cfg_parallel["analysis"]["io_workers"] = 8
    cfg_parallel["analysis"]["max_workers"] = 8
    DatasetPreparer(cfg_parallel, tmp_path, report).build_plan("site", decisions)

    assert serial_calls > 0
    assert serial_max_active == 1
    assert state["calls"] == serial_calls
    assert state["max_active"] > 1


def test_build_plan_full_integrity_sha256_consistent_in_parallel(
    tmp_path: Path,
) -> None:
    report, decisions = _build_mixed_preflight_dataset(tmp_path)

    cfg_seq = default_config()
    cfg_seq["preparation"]["integrity_mode"] = "full"
    cfg_seq["analysis"]["max_workers"] = 1
    plan_seq = DatasetPreparer(cfg_seq, tmp_path, report).build_plan(
        "site", decisions
    )

    cfg_par = default_config()
    cfg_par["preparation"]["integrity_mode"] = "full"
    cfg_par["analysis"]["io_workers"] = 8
    cfg_par["analysis"]["max_workers"] = 8
    plan_par = DatasetPreparer(cfg_par, tmp_path, report).build_plan(
        "site", decisions
    )

    assert plan_par.integrity_mode == plan_seq.integrity_mode == "full"
    assert plan_par.operations == plan_seq.operations
    ready_ops = [
        op for op in plan_par.operations if op.preflight_result == "ready"
    ]
    assert ready_ops
    for op in ready_ops:
        assert op.source_sha256_full is not None
        assert op.source_sha256_full == compute_sha256_full(
            tmp_path / op.source_relative_path
        )
    for op in plan_par.operations:
        if op.preflight_result != "ready":
            assert op.source_sha256_full is None