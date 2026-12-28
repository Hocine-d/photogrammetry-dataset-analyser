"""Tests de la détection et résolution des doublons exacts (``core/duplicates.py``).

Couvre :
- ``scan_duplicates`` : désactivation (``detect=False``), unicité des chemins,
  filtrage en 3 passes (taille unique, quick_hash unique, collision quick_hash
  à SHA-256 différents vs identiques), exclusion des empreintes partielles
  manquantes (uniquement sur groupes >= 2), mutation concurrente / erreur I/O
  en passe 3, annulation après passe 2 et en passe 3, progression et immuabilité ;
- ``duplicate_keeper_key`` et ``choose_duplicate_keeper`` : marqueurs de copie
  vs numéros de série ``IMG_0001.JPG``, longueur du chemin, ``mtime`` et ``NaN``,
  ordre insensible à la casse ;
- ``plan_duplicate_resolution`` : rapport partiel, groupes contenant des
  ``UNREADABLE``, propriétés de ``DuplicatePlan``.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from types import MappingProxyType

import pytest

from core.duplicates import (
    EMPTY_DUPLICATE_PLAN,
    choose_duplicate_keeper,
    duplicate_keeper_key,
    plan_duplicate_resolution,
    scan_duplicates,
)
from core.models import ReadResult, Severity
from readers.file_fingerprint import compute_integrity_fingerprint
from tests.factories import (
    make_file_identity,
    make_finding,
    make_photo,
    make_report,
)


def _real_identity(folder: Path, name: str, content: bytes, fp: str | None = None):
    path = folder / name
    path.write_bytes(content)
    st = path.stat()
    fingerprint = fp if fp is not None else compute_integrity_fingerprint(path)
    return make_file_identity(
        name,
        path=path,
        size_bytes=st.st_size,
        mtime_ns=st.st_mtime_ns,
        integrity_fingerprint=fingerprint,
    )


# ---------------------------------------------------------------------------
# scan_duplicates : 3 passes, exclusions & concurrence
# ---------------------------------------------------------------------------


def test_scan_duplicates_disabled_returns_empty_without_progress() -> None:
    calls: list[tuple[int, int]] = []
    hashed: list[Path] = []
    identities = (
        make_file_identity("a.jpg", size_bytes=100, integrity_fingerprint="fp"),
        make_file_identity("b.jpg", size_bytes=100, integrity_fingerprint="fp"),
    )
    def disabled_hash(path: Path) -> str:
        hashed.append(path)
        return "deadbeef"

    scan = scan_duplicates(
        identities,
        detect=False,
        on_progress=lambda d, t: calls.append((d, t)),
        full_hash_fn=disabled_hash,
    )

    assert dict(scan.quick_hashes) == {}
    assert dict(scan.sha256_fulls) == {}
    assert scan.excluded_files == ()
    assert scan.duplicate_groups == ()
    assert calls == []
    assert hashed == []


def test_scan_duplicates_rejects_duplicate_relative_paths() -> None:
    identities = (make_file_identity("a.jpg"), make_file_identity("a.jpg"))
    with pytest.raises(ValueError, match="dupliqué"):
        scan_duplicates(identities, detect=True)


def test_scan_duplicates_three_passes_and_targeted_full_hashing(
    tmp_path: Path,
) -> None:
    # 1. Taille unique (même sans empreinte) -> écarté dès la passe 1, ni hashé ni exclu.
    id_unique_size = _real_identity(tmp_path, "unique_size.jpg", b"1", fp="")
    # 2. Même taille (10000 o) mais quick_hash différent -> écarté en passe 2.
    head = b"A" * 4096
    tail = b"Z" * 4096
    id_diff_qh = _real_identity(tmp_path, "diff_qh.jpg", b"Q" * 10000)
    # 3. Collision quick_hash (même taille, mêmes tête/queue) mais contenu central différent (faux positif passe 2).
    id_false_pos = _real_identity(
        tmp_path, "false_pos.jpg", head + (b"1" * 1808) + tail
    )
    # 4. Vrais doublons exacts.
    dup_bytes = head + (b"2" * 1808) + tail
    id_dup1 = _real_identity(tmp_path, "dup_b.jpg", dup_bytes)
    id_dup2 = _real_identity(tmp_path, "dup_a.jpg", dup_bytes)

    hashed_names: list[str] = []
    progress_events: list[tuple[int, int]] = []

    def tracking_hash(path: Path) -> str:
        hashed_names.append(path.name)
        from readers.file_fingerprint import compute_sha256_full

        return compute_sha256_full(path) or ""

    scan = scan_duplicates(
        (id_unique_size, id_diff_qh, id_false_pos, id_dup1, id_dup2),
        detect=True,
        on_progress=lambda d, t: progress_events.append((d, t)),
        full_hash_fn=tracking_hash,
    )

    # Seuls les 3 fichiers en collision de quick_hash ont été hachés intégralement.
    assert sorted(hashed_names) == ["dup_a.jpg", "dup_b.jpg", "false_pos.jpg"]
    assert "unique_size.jpg" not in scan.quick_hashes
    assert scan.excluded_files == ()
    assert len(scan.duplicate_groups) == 1
    digest, paths = scan.duplicate_groups[0]
    assert digest == scan.sha256_fulls["dup_a.jpg"]
    assert paths == ("dup_a.jpg", "dup_b.jpg")
    assert progress_events[0] == (0, 5)
    assert progress_events[-1] == (5, 5)
    assert all(
        progress_events[i] <= progress_events[i + 1]
        for i in range(len(progress_events) - 1)
    )

    # Immuabilité de DuplicateScan
    assert isinstance(scan.quick_hashes, MappingProxyType)
    assert isinstance(scan.sha256_fulls, MappingProxyType)
    with pytest.raises(AttributeError):
        scan.duplicate_groups = ()  # type: ignore[misc]


def test_scan_duplicates_excludes_missing_fingerprints_on_same_size_only(
    tmp_path: Path, caplog
) -> None:
    id_unique_no_fp = make_file_identity(
        "unique_no_fp.jpg", size_bytes=50, integrity_fingerprint=None
    )
    id_same_size_no_fp = make_file_identity(
        "missing_fp.jpg", size_bytes=100, integrity_fingerprint=None
    )
    id_same_size_ok = _real_identity(tmp_path, "valid.jpg", b"X" * 100)

    with caplog.at_level(logging.WARNING, logger="core.duplicates"):
        scan = scan_duplicates(
            (id_unique_no_fp, id_same_size_no_fp, id_same_size_ok),
            detect=True,
        )

    assert scan.excluded_files == ("missing_fp.jpg",)
    assert "unique_no_fp.jpg" not in scan.excluded_files
    assert scan.duplicate_groups == ()
    assert any("missing_fp.jpg" in rec.getMessage() for rec in caplog.records)


def test_scan_duplicates_handles_pass3_errors_and_concurrent_modifications(
    tmp_path: Path,
) -> None:
    p_mod_during = _real_identity(tmp_path, "mod_during.jpg", b"same-content")
    p_mod_before = _real_identity(tmp_path, "mod_before.jpg", b"same-content")
    p_oserror = _real_identity(tmp_path, "io_err.jpg", b"same-content")
    p_ok = _real_identity(tmp_path, "ok.jpg", b"same-content")

    # Mutation avant passe 3 -> rejeté quand verify_identity=True
    p_mod_before.path.write_bytes(b"changed-before!!")
    os.utime(p_mod_before.path, ns=(p_mod_before.mtime_ns + 5, p_mod_before.mtime_ns + 5))

    def flaky_hash(path: Path) -> str | None:
        if path.name == "io_err.jpg":
            raise OSError("lecture disque impossible")
        if path.name == "mod_during.jpg":
            # Simule modification concurrente pendant la lecture SHA-256
            path.write_bytes(b"changed-during!!")
            return "abcd" * 16
        return "abcd" * 16

    scan = scan_duplicates(
        (p_mod_during, p_mod_before, p_oserror, p_ok),
        detect=True,
        full_hash_fn=flaky_hash,
        verify_identity=True,
    )

    # Aucun de ces cas ne va dans excluded_files (réservé à passe 2), et seul ok.jpg reste -> 0 groupe.
    assert scan.excluded_files == ()
    assert dict(scan.sha256_fulls) == {"ok.jpg": "abcd" * 16}
    assert scan.duplicate_groups == ()


def test_scan_duplicates_cancellation_after_pass2_and_mid_pass3(
    tmp_path: Path,
) -> None:
    id_a = _real_identity(tmp_path, "a.jpg", b"same")
    id_b = _real_identity(tmp_path, "b.jpg", b"same")
    id_c = _real_identity(tmp_path, "c.jpg", b"same")

    # 1. Annulation dès la fin de la passe 2
    progress_p2: list[tuple[int, int]] = []
    scan_p2 = scan_duplicates(
        (id_a, id_b),
        detect=True,
        cancel_check=lambda: True,
        on_progress=lambda d, t: progress_p2.append((d, t)),
    )
    assert set(scan_p2.quick_hashes) == {"a.jpg", "b.jpg"}
    assert dict(scan_p2.sha256_fulls) == {}
    assert scan_p2.duplicate_groups == ()
    assert (2, 2) not in progress_p2

    # 2. Annulation en passe 3 après le 1er SHA-256 complet
    hashed = 0
    progress_p3: list[tuple[int, int]] = []

    def cancel_after_one() -> bool:
        return hashed >= 1

    def count_hash(_path: Path) -> str:
        nonlocal hashed
        hashed += 1
        return "ffff" * 16

    scan_p3 = scan_duplicates(
        (id_a, id_b, id_c),
        detect=True,
        cancel_check=cancel_after_one,
        on_progress=lambda d, t: progress_p3.append((d, t)),
        full_hash_fn=count_hash,
    )
    assert len(scan_p3.sha256_fulls) == 1
    assert scan_p3.duplicate_groups == ()
    assert (3, 3) not in progress_p3


# ---------------------------------------------------------------------------
# choose_duplicate_keeper & duplicate_keeper_key
# ---------------------------------------------------------------------------


def test_choose_duplicate_keeper_criteria_hierarchy() -> None:
    assert choose_duplicate_keeper([], {}) is None

    # 1. Marqueurs de copie évités (IMG_0001.JPG n'est PAS un marqueur de copie)
    assert (
        choose_duplicate_keeper(
            ["IMG_0001 (1).JPG", "IMG_0001_copy2.JPG", "IMG_0001_copie.JPG", "IMG_0001.JPG"],
            {"IMG_0001 (1).JPG": 1.0, "IMG_0001.JPG": 999.0},
        )
        == "IMG_0001.JPG"
    )
    assert (
        choose_duplicate_keeper(
            ["site_duplicata.jpg", "site_duplicate.jpg", "site[copy].jpg", "site_ok.jpg"],
            {},
        )
        == "site_ok.jpg"
    )

    # 2. Chemin le plus court (à marqueur égal)
    assert (
        choose_duplicate_keeper(
            ["a_longer_name.jpg", "a.jpg"],
            {"a_longer_name.jpg": 1.0, "a.jpg": 500.0},
        )
        == "a.jpg"
    )

    # 3. mtime le plus ancien (NaN traité comme le moins prioritaire ; absent -> 0.0)
    assert (
        choose_duplicate_keeper(
            ["b.jpg", "a.jpg", "c.jpg"],
            {"b.jpg": 10.0, "a.jpg": float("nan"), "c.jpg": 5.0},
        )
        == "c.jpg"
    )
    assert (
        choose_duplicate_keeper(
            ["present.jpg", "absent_.jpg"],
            {"present.jpg": 100.0},
        )
        == "absent_.jpg"
    )

    # 4. Ordre alphabétique insensible à la casse (à longueur et mtime égaux)
    assert (
        choose_duplicate_keeper(
            ["photo_b.jpg", "Photo_A.jpg"],
            {"photo_b.jpg": 10.0, "Photo_A.jpg": 10.0},
        )
        == "Photo_A.jpg"
    )
    # Clé identique si seule la casse diffère avec même mtime
    assert duplicate_keeper_key("Photo.jpg", 10.0) == duplicate_keeper_key("photo.jpg", 10.0)


# ---------------------------------------------------------------------------
# plan_duplicate_resolution
# ---------------------------------------------------------------------------


def test_plan_duplicate_resolution_ignores_partial_and_unreadable_and_computes_counts() -> None:
    p_orig = make_photo("IMG_01.jpg", mtime=10.0)
    p_copy = make_photo("IMG_01 (1).jpg", mtime=5.0)
    p_unreadable = make_photo("IMG_01_bad.jpg", read_result=ReadResult.UNREADABLE)
    p_other = make_photo("solo.jpg")

    f_valid = make_finding(
        "duplicate_exact",
        Severity.AVERTISSEMENT,
        ("IMG_01 (1).jpg", "IMG_01.jpg", "IMG_01_bad.jpg"),
    )
    # Groupe réduit à 1 photo exploitable + 1 illisible -> ignoré
    f_only_one_usable = make_finding(
        "duplicate_exact",
        Severity.AVERTISSEMENT,
        ("solo.jpg", "IMG_01_bad.jpg"),
    )
    f_unrelated = make_finding("iso_high", Severity.ATTENTION, ("IMG_01.jpg",))

    # Rapport partiel -> EMPTY_DUPLICATE_PLAN
    partial_report = make_report(
        photos=(p_orig, p_copy), findings=(f_valid,), is_partial=True
    )
    assert plan_duplicate_resolution(partial_report) is EMPTY_DUPLICATE_PLAN

    # Rapport complet
    report = make_report(
        photos=(p_orig, p_copy, p_unreadable, p_other),
        findings=(f_valid, f_only_one_usable, f_unrelated),
    )
    plan = plan_duplicate_resolution(report)

    assert plan.resolved is True
    assert plan.group_count == 1
    assert plan.file_count == 2
    assert plan.copy_count == 1
    assert plan.keepers == frozenset({"IMG_01.jpg"})
    assert plan.rejected == frozenset({"IMG_01 (1).jpg"})