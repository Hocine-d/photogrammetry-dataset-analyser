"""Tests du stockage des décisions et des instantanés immuables (``core/decisions.py``).

Couvre :
- ``DecisionStore`` : initialisation (``UNUSABLE`` vs ``TO_REVIEW`` sur tous
  ``ReadResult``), détection des chemins dupliqués, ``status_of`` / ``KeyError`` ;
- ``set_status`` : validation des types, atomicité sur erreur ``KeyError``,
  verrouillage bidirectionnel de ``PhotoStatus.UNUSABLE`` (cible verrouillée
  et refus d'assigner ``UNUSABLE`` avec journalisation ``WARNING`` / ``DEBUG``) ;
- ``materialize_implicit_kept``, ``counts``, ``pending_count`` ;
- ``DecisionSnapshot`` : validation d'entrée, indépendance après mutations du
  store ou du mapping source, immuabilité (``MappingProxyType``, ``__setattr__``,
  ``__delattr__``), accesseurs triés, hachage/égalité et accès concurrents.
"""

from __future__ import annotations

import logging
import threading

import pytest

from core.decisions import DecisionSnapshot, DecisionStore
from core.models import PhotoStatus, ReadResult
from tests.factories import make_photo, make_report

# ---------------------------------------------------------------------------
# Initialisation & accès de base (DecisionStore)
# ---------------------------------------------------------------------------


def test_store_initializes_statuses_from_read_results_and_rejects_duplicates() -> None:
    photos = (
        make_photo("ok.jpg", read_result=ReadResult.OK),
        make_photo("raw.cr3", read_result=ReadResult.METADATA_ONLY),
        make_photo("other.xyz", read_result=ReadResult.UNSUPPORTED),
        make_photo("bad.jpg", read_result=ReadResult.UNREADABLE, read_error="corrompu"),
    )
    store = DecisionStore(make_report(photos=photos))

    assert store.status_of("ok.jpg") == PhotoStatus.TO_REVIEW
    assert store.status_of("raw.cr3") == PhotoStatus.TO_REVIEW
    assert store.status_of("other.xyz") == PhotoStatus.TO_REVIEW
    assert store.status_of("bad.jpg") == PhotoStatus.UNUSABLE
    assert store.counts() == {
        "to_review": 3,
        "kept": 0,
        "rejected": 0,
        "unusable": 1,
    }
    assert store.pending_count() == 3

    with pytest.raises(KeyError):
        store.status_of("inconnu.jpg")

    dup_report = make_report(photos=(make_photo("a.jpg"), make_photo("a.jpg")))
    with pytest.raises(ValueError, match="dupliqué"):
        DecisionStore(dup_report)


# ---------------------------------------------------------------------------
# set_status : validation, atomicité, verrouillage UNUSABLE
# ---------------------------------------------------------------------------


def test_store_set_status_validation_and_atomicity() -> None:
    report = make_report(photos=(make_photo("a.jpg"), make_photo("b.jpg")))
    store = DecisionStore(report)

    # Chaîne unique ou bytes interdits (évite d'itérer caractère par caractère)
    for bad_paths in ("a.jpg", b"a.jpg", bytearray(b"a.jpg")):
        with pytest.raises(TypeError):
            store.set_status(bad_paths, PhotoStatus.KEPT)  # type: ignore[arg-type]

    # Chaîne brute ou type invalide refusé pour status
    for bad_status in ("kept", None, 1):
        with pytest.raises(TypeError):
            store.set_status(["a.jpg"], bad_status)  # type: ignore[arg-type]

    # Atomicité : un chemin inconnu en fin de lot empêche toute mutation partielle
    with pytest.raises(KeyError):
        store.set_status(["a.jpg", "inconnu.jpg"], PhotoStatus.REJECTED)
    assert store.status_of("a.jpg") == PhotoStatus.TO_REVIEW


def test_store_unusable_is_strictly_locked_in_both_directions(caplog) -> None:
    report = make_report(
        photos=(
            make_photo("ok.jpg"),
            make_photo("bad.jpg", read_result=ReadResult.UNREADABLE),
        )
    )
    store = DecisionStore(report)

    # 1. Passer un lot contenant UNUSABLE vers REJECTED : ok.jpg mute, bad.jpg reste UNUSABLE.
    with caplog.at_level(logging.DEBUG, logger="core.decisions"):
        store.set_status(["ok.jpg", "bad.jpg"], PhotoStatus.REJECTED)

    assert store.status_of("ok.jpg") == PhotoStatus.REJECTED
    assert store.status_of("bad.jpg") == PhotoStatus.UNUSABLE
    assert any(
        rec.levelno == logging.DEBUG and "bad.jpg" in rec.getMessage()
        for rec in caplog.records
    )

    # 2. Tenter d'assigner UNUSABLE à une photo modifiable : ignoré avec WARNING unique.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="core.decisions"):
        store.set_status(["ok.jpg", "bad.jpg"], PhotoStatus.UNUSABLE)

    assert store.status_of("ok.jpg") == PhotoStatus.REJECTED
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "ok.jpg" in warnings[0].getMessage()

    # 3. Assigner UNUSABLE uniquement sur bad.jpg (déjà UNUSABLE) : pas de WARNING parasite.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="core.decisions"):
        store.set_status(["bad.jpg"], PhotoStatus.UNUSABLE)
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


# ---------------------------------------------------------------------------
# materialize_implicit_kept & snapshot
# ---------------------------------------------------------------------------


def test_materialize_implicit_kept_converts_only_to_review() -> None:
    report = make_report(
        photos=(
            make_photo("pending.jpg"),
            make_photo("explicit_kept.jpg"),
            make_photo("rej.jpg"),
            make_photo("bad.jpg", read_result=ReadResult.UNREADABLE),
        )
    )
    store = DecisionStore(report)
    store.set_status(["explicit_kept.jpg"], PhotoStatus.KEPT)
    store.set_status(["rej.jpg"], PhotoStatus.REJECTED)

    store.materialize_implicit_kept()

    assert store.status_of("pending.jpg") == PhotoStatus.KEPT
    assert store.status_of("explicit_kept.jpg") == PhotoStatus.KEPT
    assert store.status_of("rej.jpg") == PhotoStatus.REJECTED
    assert store.status_of("bad.jpg") == PhotoStatus.UNUSABLE
    assert store.pending_count() == 0

    # Le dict retourné par counts() est une copie indépendante
    counts = store.counts()
    counts["kept"] = 999
    assert store.counts()["kept"] == 2


def test_snapshot_is_independent_immutable_sorted_and_hashable() -> None:
    report = make_report(
        photos=(
            make_photo("z.jpg"),
            make_photo("a.jpg"),
            make_photo("m.jpg"),
            make_photo("u.jpg", read_result=ReadResult.UNREADABLE),
        )
    )
    store = DecisionStore(report)
    store.set_status(["a.jpg"], PhotoStatus.KEPT)
    store.set_status(["m.jpg"], PhotoStatus.REJECTED)

    snap = store.snapshot()

    # Muter le store après coup n'affecte jamais le snapshot
    store.materialize_implicit_kept()
    store.set_status(["a.jpg"], PhotoStatus.REJECTED)
    assert snap.status_of("z.jpg") == PhotoStatus.TO_REVIEW
    assert snap.status_of("a.jpg") == PhotoStatus.KEPT
    assert snap.status_of("absent.jpg") is None

    # Accesseurs triés et protocole conteneur
    assert snap.kept_paths() == ("a.jpg",)
    assert snap.rejected_paths() == ("m.jpg",)
    assert snap.unusable_paths() == ("u.jpg",)
    assert snap.to_review_paths() == ("z.jpg",)
    assert snap.items() == (
        ("a.jpg", PhotoStatus.KEPT),
        ("m.jpg", PhotoStatus.REJECTED),
        ("u.jpg", PhotoStatus.UNUSABLE),
        ("z.jpg", PhotoStatus.TO_REVIEW),
    )
    assert "a.jpg" in snap and "absent.jpg" not in snap
    assert len(snap) == 4
    assert repr(snap) == "DecisionSnapshot(count=4)"

    # Immuabilité stricte
    with pytest.raises(TypeError):
        snap.statuses["a.jpg"] = PhotoStatus.REJECTED  # type: ignore[index]
    with pytest.raises(AttributeError):
        snap.extra = 1  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        del snap._statuses  # type: ignore[attr-defined]

    # Égalité et hachage indépendants de l'ordre d'insertion du mapping source
    raw_dict = {
        "u.jpg": PhotoStatus.UNUSABLE,
        "z.jpg": PhotoStatus.TO_REVIEW,
        "m.jpg": PhotoStatus.REJECTED,
        "a.jpg": PhotoStatus.KEPT,
    }
    snap2 = DecisionSnapshot(raw_dict)
    raw_dict["a.jpg"] = PhotoStatus.REJECTED  # mutation externe sans effet sur snap2
    assert snap == snap2
    assert hash(snap) == hash(snap2)
    assert len({snap, snap2}) == 1


def test_snapshot_rejects_invalid_inputs() -> None:
    with pytest.raises(TypeError):
        DecisionSnapshot([("a.jpg", PhotoStatus.KEPT)])  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        DecisionSnapshot({123: PhotoStatus.KEPT})  # type: ignore[dict-item]
    with pytest.raises(TypeError):
        DecisionSnapshot({"a.jpg": "kept"})  # type: ignore[dict-item]


def test_store_thread_safe_snapshot_during_concurrent_updates() -> None:
    photos = tuple(make_photo(f"p_{i:02d}.jpg") for i in range(40))
    store = DecisionStore(make_report(photos=photos))
    errors: list[Exception] = []

    def writer() -> None:
        try:
            for i in range(40):
                store.set_status([f"p_{i:02d}.jpg"], PhotoStatus.REJECTED)
                store.set_status([f"p_{i:02d}.jpg"], PhotoStatus.KEPT)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def reader() -> None:
        try:
            for _ in range(40):
                snap = store.snapshot()
                counts = store.counts()
                assert len(snap) == 40
                assert sum(counts.values()) == 40
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t_w = threading.Thread(target=writer)
    t_r = threading.Thread(target=reader)
    t_w.start()
    t_r.start()
    t_w.join()
    t_r.join()
    assert errors == []