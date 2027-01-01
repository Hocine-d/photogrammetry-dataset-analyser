"""Tests du module d'édition et d'export EXIF/GPS (``services/exif_editor.py``).

Teste les contrats publics et quelques helpers internes du module, à l'aide
des doubles partagés de ``tests/conftest.py`` :
- ``check_strip_all_confirmation`` ;
- ``export_gps`` : périmètre racine seule, formats photo RAW/HEIC, 16 colonnes,
  états ``ok`` / ``incomplete`` / ``absent`` / ``unknown`` et ``gps_issue``,
  priorité ``EXIF > XMP > autres``, nom d'appareil sans double marque,
  création exclusive (``_2`` .. saturation à 100), dataset sans GPS (``INFO``
  sans ``WARNING``), lots (``batch_size``), ``prep_dir`` personnalisé, erreurs
  ExifTool et annulation (avant lecture, entre lots, pendant écriture CSV) ;
- journal de traçabilité : ajout multi-sessions, réparation de fin de ligne,
  bascule vers ``exif_edit_mapping_v2.csv`` sur en-tête historique
  (``sha256_*``), inconnu ou illisible, validation du repli et initialisation
  limitée aux fichiers vides/BOM ;
- ``strip_gps`` : JPEG/TIFF uniquement, ``skipped_no_gps``, vérifications
  avant/après cohérentes, ``failed_residual_gps`` (MakerNotes et troncature),
  classification ``stderr`` et échecs de relecture (y compris timeout en
  relecture), timeout avec relance unique (reprise réussie puis arrêt au
  2e timeout), crash mid-batch, échec au démarrage/pré-lecture, empreinte
  indisponible et annulation ;
- ``strip_all`` : JPEG seul (TIFF ignoré), ``--ICC_Profile:all``, détection
  ``failed_icc_lost`` (sans faux positif si ICC absent avant), tolérance des
  familles techniques non descriptives, erreurs de relecture et résidus ;
- ``has_existing_gps_export``, ``read_gps_csv`` et ``read_mapping_csv``.
"""

from __future__ import annotations

import csv
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from config.defaults import default_config
from core.exceptions import ExifToolError, ExifToolTimeoutError, PreparationRefusedError
from readers.exiftool_client import StayOpenResult
from readers.file_fingerprint import compute_integrity_fingerprint
from services import exif_editor
from services.exif_editor import (
    GPS_EXPORT_COLUMNS,
    GPS_STATE_ABSENT,
    GPS_STATE_INCOMPLETE,
    GPS_STATE_OK,
    GPS_STATE_UNKNOWN,
    JOURNAL_FILENAME,
    JOURNAL_FILENAME_V2,
    MAPPING_COLUMNS,
    RESULT_DONE,
    RESULT_ICC_LOST,
    RESULT_IO,
    RESULT_NO_GPS,
    RESULT_OTHER,
    RESULT_PERMISSION,
    RESULT_RESIDUAL_GPS,
    RESULT_UNSUPPORTED,
    STRIP_ALL_CONFIRMATION,
    ExifEditCallbacks,
    check_strip_all_confirmation,
    export_gps,
    has_existing_gps_export,
    read_gps_csv,
    read_mapping_csv,
    strip_all,
    strip_gps,
)
from tests.conftest import FakeExifToolClient, FakeStayOpenProcess


def _gps_payload(**extra: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "EXIF:GPSLatitude": 48.8566,
        "EXIF:GPSLatitudeRef": "N",
        "EXIF:GPSLongitude": 2.3522,
        "EXIF:GPSLongitudeRef": "E",
        "EXIF:GPSAltitude": 35.5,
        "EXIF:GPSAltitudeRef": 0,
    }
    payload.update(extra)
    return payload


def _fake_client(**kwargs: Any) -> Any:
    """Construit le double compatible duck typing attendu par les services."""
    return FakeExifToolClient(**kwargs)


# ---------------------------------------------------------------------------
# Confirmation de suppression totale
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (STRIP_ALL_CONFIRMATION, True),
        ("  SUPPRIMER \n", True),
        ("supprimer", False),
        ("Supprimer", False),
        ("SUPPRIMER !", False),
        ("", False),
    ],
)
def test_check_strip_all_confirmation(text: str, expected: bool) -> None:
    assert check_strip_all_confirmation(text) is expected


# ---------------------------------------------------------------------------
# export_gps
# ---------------------------------------------------------------------------


def test_export_gps_perimeter_states_issues_callbacks_and_fingerprints(
    tmp_path: Path,
) -> None:
    cfg = default_config()
    # Sous-dossiers et fichiers non photo restent hors périmètre d'export GPS.
    (tmp_path / "_Rejected").mkdir()
    (tmp_path / "_Rejected" / "hidden.jpg").write_bytes(b"ignored")
    (tmp_path / "notes.txt").write_text("txt", encoding="utf-8")

    for name in (
        "ok.jpg",
        "raw.cr3",
        "other_family.jpg",
        "null_island.jpg",
        "no_lat.jpg",
        "no_lon.jpg",
        "alt_only.jpg",
        "no_ref.jpg",
        "out_of_bounds.jpg",
        "dop_only.jpg",
        "no_gps.jpg",
        "unreadable.jpg",
        "omitted.jpg",
    ):
        (tmp_path / name).write_bytes(f"data-{name}".encode())

    client = _fake_client(
        omit_files={"omitted.jpg"},
        metadata_by_name={
            "ok.jpg": {
                "EXIF:Make": "Sony",
                "EXIF:Model": "Sony ILCE-7RM4",
                "XMP:Make": "AutreMarque",
                "EXIF:GPSLatitude": 48.8566123,
                "EXIF:GPSLongitude": 2.3522456,
                "EXIF:GPSAltitude": " 35.4 ",
                "EXIF:GPSLatitudeRef": "N",
                "EXIF:GPSLongitudeRef": "E",
                "EXIF:GPSAltitudeRef": 0,
                "EXIF:GPSDOP": 1.2,
                "GPSHPositioningError": 0.45,
                "EXIF:GPSMeasureMode": 3,
                "EXIF:GPSImgDirection": 180.0,
                "EXIF:GPSImgDirectionRef": "T",
                "XMP-exif:GPSLatitude": 10.0,  # EXIF prioritaire sur XMP
            },
            "raw.cr3": {
                "XMP-exif:GPSLatitude": -22.9068,
                "XMP-exif:GPSLongitude": -43.1729,
                "XMP-exif:GPSLatitudeRef": "S",
                "XMP-exif:GPSLongitudeRef": "W",
                "GPSHPositioningError": "non_numerique",
            },
            "other_family.jpg": {
                "MakerNotes:GPSLatitude": 45.0,
                "MakerNotes:GPSLongitude": 5.0,
                "MakerNotes:GPSLatitudeRef": "N",
                "MakerNotes:GPSLongitudeRef": "E",
                "XMP:Make": "Nikon",
                "XMP:Model": "Z6",
            },
            "null_island.jpg": {
                "EXIF:GPSLatitude": 0.0,
                "EXIF:GPSLongitude": 0.0,
                "EXIF:GPSLatitudeRef": "N",
                "EXIF:GPSLongitudeRef": "E",
            },
            "no_lat.jpg": {"EXIF:GPSLongitude": 2.3},
            "no_lon.jpg": {"EXIF:GPSLatitude": 48.8},
            "alt_only.jpg": {"EXIF:GPSAltitude": 120.0},
            "no_ref.jpg": {"EXIF:GPSLatitude": 48.0, "EXIF:GPSLongitude": 2.0},
            "out_of_bounds.jpg": {"EXIF:GPSLatitude": 95.0, "EXIF:GPSLongitude": 2.0},
            "dop_only.jpg": {"EXIF:GPSDOP": 2.0},
            "no_gps.jpg": {
                "Make": "Canon",
                "Model": "EOS R5",
                "Warning": "tag mineur",
                "EXIF:": "vide",
            },
            "unreadable.jpg": {"Error": "File format error", "Warning": "ignoré"},
        },
    )

    progress: list[tuple[int, int, str]] = []
    processed: list[tuple[str, str, str]] = []
    callbacks = ExifEditCallbacks(
        on_progress=lambda done, total, label: progress.append((done, total, label)),
        on_file_processed=lambda rel, res, err: processed.append((rel, res, err)),
    )

    summary = export_gps(tmp_path, cfg, client, callbacks=callbacks)

    assert summary.operation == "export_gps"
    assert summary.export_file is not None and summary.export_file.is_file()
    assert summary.export_file.parent == tmp_path / "_prep" / "reports"
    assert summary.processed_count == 10   # ok + raw + other_family + 7 incomplets/unknown_sign
    assert summary.skipped_no_gps_count == 1  # no_gps.jpg
    assert summary.skipped_unsupported_count == 1  # notes.txt
    assert summary.failed_count == 2  # unreadable.jpg + omitted.jpg

    # Vérifie le CSV d'export (BOM UTF-8 + 16 colonnes)
    assert summary.export_file.read_bytes().startswith(b"\xef\xbb\xbf")
    with summary.export_file.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader)
        export_rows = {row[2]: row for row in reader}

    assert tuple(header) == GPS_EXPORT_COLUMNS
    assert len(export_rows) == 13
    assert export_rows["ok.jpg"][3] == "Sony ILCE-7RM4"  # EXIF > XMP, pas de double marque
    assert export_rows["ok.jpg"][4:11] == [
        GPS_STATE_OK,
        "",
        "48.8566123",
        "2.3522456",
        "35.40",
        "0",
        "EXIF+XMP",
    ]
    assert export_rows["raw.cr3"][4] == GPS_STATE_OK and export_rows["raw.cr3"][10] == "XMP"
    assert export_rows["raw.cr3"][12] == ""
    assert export_rows["other_family.jpg"][3] == "Nikon Z6"
    assert export_rows["other_family.jpg"][4] == GPS_STATE_OK
    assert export_rows["other_family.jpg"][10] == "MakerNotes"
    assert export_rows["null_island.jpg"][4:6] == [GPS_STATE_INCOMPLETE, "null_island"]
    assert export_rows["no_lat.jpg"][4:6] == [GPS_STATE_INCOMPLETE, "missing_latitude"]
    assert export_rows["no_lon.jpg"][4:6] == [GPS_STATE_INCOMPLETE, "missing_longitude"]
    assert export_rows["alt_only.jpg"][4:6] == [GPS_STATE_INCOMPLETE, "altitude_only"]
    assert export_rows["no_ref.jpg"][4:6] == [GPS_STATE_OK, "unknown_sign"]
    assert export_rows["out_of_bounds.jpg"][4:6] == [GPS_STATE_INCOMPLETE, "unparseable"]
    assert export_rows["dop_only.jpg"][4:6] == [GPS_STATE_INCOMPLETE, "unparseable"]
    assert export_rows["no_gps.jpg"][4:6] == [GPS_STATE_ABSENT, ""]
    assert export_rows["unreadable.jpg"][4:6] == [GPS_STATE_UNKNOWN, "unreadable"]
    assert export_rows["omitted.jpg"][4:6] == [GPS_STATE_UNKNOWN, "unreadable"]

    # Empreintes vides dans le journal lors d'un export lecture seule
    journal_rows = {r["relative_path"]: r for r in read_mapping_csv(summary.mapping_file)}
    assert all(
        r["fingerprint_before"] == "" and r["fingerprint_after"] == ""
        for r in journal_rows.values()
    )
    assert journal_rows["no_gps.jpg"]["operation_result"] == RESULT_NO_GPS
    assert journal_rows["no_gps.jpg"]["operation_error"] == "tag mineur"
    assert journal_rows["notes.txt"]["operation_result"] == RESULT_UNSUPPORTED
    assert journal_rows["omitted.jpg"]["operation_result"] == RESULT_IO

    # Callbacks de progression et de fichier
    assert processed[0][0] == "notes.txt"
    assert progress[0][1] == 14
    assert progress[-1][:2] == (14, 14)

    # read_gps_csv exclut absent & unknown mais conserve ok & incomplete
    reinjectable = read_gps_csv(summary.export_file)
    assert "ok.jpg" in reinjectable and "null_island.jpg" in reinjectable
    assert "no_gps.jpg" not in reinjectable and "unreadable.jpg" not in reinjectable
    assert "omitted.jpg" not in reinjectable


def test_export_gps_batches_and_invalid_batch_size(tmp_path: Path) -> None:
    cfg = default_config()
    for index in range(5):
        (tmp_path / f"{index}.jpg").write_bytes(b"img")

    client = _fake_client(batch_size=2)
    summary = export_gps(tmp_path, cfg, client)

    assert summary.export_file is not None
    assert sorted(len(paths) for paths, _args in client.read_calls) == [1, 2, 2]

    # Mode explicite à 1 worker de lecture : ordre de lots strict.
    cfg_serial = default_config()
    cfg_serial["exiftool"]["read_workers"] = 1
    serial_client = _fake_client(batch_size=2)
    (tmp_path / "_prep").rename(tmp_path / "_prep_saved")
    summary_serial = export_gps(tmp_path, cfg_serial, serial_client)
    assert summary_serial.export_file is not None
    assert [len(paths) for paths, _args in serial_client.read_calls] == [2, 2, 1]

    # batch_size invalide -> repli sûr sans boucle infinie
    for bad_batch_size in (0, -3, "x", True, None):
        client_bad = _fake_client(batch_size=bad_batch_size)  # type: ignore[arg-type]
        summary_bad = export_gps(tmp_path, cfg, client_bad)
        assert summary_bad.export_file is not None
        assert sum(len(paths) for paths, _args in client_bad.read_calls) == 5

    # Annulation entre deux lots de lecture (après réception du 1er lot, séquentiel)
    batch_client = _fake_client(batch_size=2)
    cancelled = export_gps(
        tmp_path,
        cfg_serial,
        batch_client,
        cancel_check=lambda: len(batch_client.read_calls) >= 1,
    )
    assert cancelled.export_file is None
    assert len(batch_client.read_calls) == 1


def test_export_gps_without_gps_logs_info_without_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = default_config()
    (tmp_path / "a.jpg").write_bytes(b"aaaa")
    (tmp_path / "b.png").write_bytes(b"bbbb")
    client = _fake_client()

    with caplog.at_level("INFO", logger="services.exif_editor"):
        summary = export_gps(tmp_path, cfg, client, callbacks=ExifEditCallbacks())

    assert summary.export_file is not None
    rows = read_mapping_csv(summary.export_file)
    assert {row["gps_state"] for row in rows} == {GPS_STATE_ABSENT}
    info_msgs = [
        r for r in caplog.records if "aucune coordonnée GPS exploitable" in r.message
    ]
    assert info_msgs and info_msgs[0].levelname == "INFO"
    assert not any(
        r.levelname == "WARNING" and "GPS" in r.message for r in caplog.records
    )


def test_export_gps_logs_perimeter_and_supports_custom_prep_dir(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "a.jpg").write_bytes(b"img")
    cfg = default_config()
    cfg["preparation"]["prep_dir"] = "travail"

    client = _fake_client(metadata_by_name={"a.jpg": _gps_payload()})
    with caplog.at_level("INFO", logger="services.exif_editor"):
        summary1 = export_gps(tmp_path, cfg, client)
    assert summary1.export_file is not None
    assert summary1.export_file.parent == tmp_path / "travail" / "reports"
    assert summary1.mapping_file.parent == tmp_path / "travail"
    assert any("aucun _Rejected/" in r.message for r in caplog.records)

    caplog.records.clear()
    (tmp_path / "_Rejected").mkdir()
    with caplog.at_level("INFO", logger="services.exif_editor"):
        export_gps(tmp_path, cfg, client)
    assert any("_Rejected/ présent" in r.message for r in caplog.records)


@pytest.mark.parametrize(
    "invalid_prep_dir",
    [
        "../hors_dataset",
        "/hors_dataset",
        "C:/hors_dataset",
        "_prep/../../hors_dataset",
        123,
    ],
)
def test_prep_dir_refuses_path_outside_dataset(
    tmp_path: Path, invalid_prep_dir: object
) -> None:
    cfg = default_config()
    cfg["preparation"]["prep_dir"] = invalid_prep_dir

    with pytest.raises(PreparationRefusedError, match="prep_dir"):
        exif_editor._prep_dir(tmp_path, cfg)


def test_export_gps_refuses_prep_dir_outside_dataset(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.jpg").write_bytes(b"img")
    cfg = default_config()
    cfg["preparation"]["prep_dir"] = "../hors_dataset"

    with pytest.raises(PreparationRefusedError, match="prep_dir"):
        export_gps(
            source,
            cfg,
            _fake_client(metadata_by_name={"a.jpg": _gps_payload()}),
        )

    assert not (tmp_path / "hors_dataset").exists()


def test_export_gps_logs_custom_rejected_directory(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "a.jpg").write_bytes(b"img")
    (tmp_path / "RejetsPersonnalises").mkdir()
    cfg = default_config()
    cfg["preparation"]["move_rejected_to"] = "RejetsPersonnalises"
    client = _fake_client(metadata_by_name={"a.jpg": _gps_payload()})

    with caplog.at_level("INFO", logger="services.exif_editor"):
        summary = export_gps(tmp_path, cfg, client)

    assert summary.export_file is not None
    assert any("RejetsPersonnalises/ présent" in r.message for r in caplog.records)
    assert not any("aucun _Rejected/" in r.message for r in caplog.records)


def test_export_gps_never_overwrites_on_same_second_collision_and_exhausts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Le nom de dossier doit rester valide sous Windows ; seul le libellé
    # métier du dataset porte les caractères que le CSV doit assainir.
    source = tmp_path / "dataset_source"
    source.mkdir()
    (source / "a.jpg").write_bytes(b"img")
    monkeypatch.setattr(exif_editor, "_dataset_label", lambda _source: 'Mon:Dataset?"Test')
    cfg = default_config()
    client = _fake_client(metadata_by_name={"a.jpg": {"Make": "Canon"}})

    fixed_dt = datetime(2026, 7, 1, 12, 0, 0)

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_dt if tz is None else fixed_dt.replace(tzinfo=tz)

    monkeypatch.setattr(exif_editor, "datetime", _FixedDatetime)

    s1 = export_gps(source, cfg, client)
    s2 = export_gps(source, cfg, client)

    assert s1.export_file is not None and s2.export_file is not None
    assert s1.export_file != s2.export_file
    assert s1.export_file.name == "geolocalisation_Mon_Dataset__Test_2026-07-01_12h00m00s.csv"
    assert s2.export_file.name == "geolocalisation_Mon_Dataset__Test_2026-07-01_12h00m00s_2.csv"

    # Le journal reste append-only avec un seul en-tête sur les 2 appels
    journal_rows = read_mapping_csv(s2.mapping_file)
    assert len(journal_rows) == 2

    # Saturation des 100 noms possibles -> FileExistsError explicite
    reports_dir = s1.export_file.parent
    stem = "geolocalisation_Mon_Dataset__Test_2026-07-01_12h00m00s"
    for attempt in range(3, 101):
        (reports_dir / f"{stem}_{attempt}.csv").write_text("x", encoding="utf-8")

    with pytest.raises(FileExistsError, match="après 100 essais"):
        export_gps(source, cfg, client)


def test_export_gps_resolves_dot_source_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "mon_dossier"
    source.mkdir()
    (source / "a.jpg").write_bytes(b"img")
    monkeypatch.chdir(source)
    summary = export_gps(Path("."), default_config(), _fake_client())
    assert summary.export_file is not None
    assert summary.export_file.name.startswith("geolocalisation_mon_dossier_")


@pytest.mark.parametrize(
    ("exc", "expected_substr"),
    [
        (ExifToolTimeoutError("timeout"), "timeout de lecture"),
        (ExifToolError("ExifTool cassé"), "lecture ExifTool impossible"),
    ],
)
def test_export_gps_read_errors_list_unknown_rows(
    tmp_path: Path, exc: Exception, expected_substr: str
) -> None:
    cfg = default_config()
    (tmp_path / "a.jpg").write_bytes(b"img")
    read_errors: list[str] = []
    failing_client = _fake_client(
        read_handler=lambda *_a: (_ for _ in ()).throw(exc)
    )
    summary = export_gps(
        tmp_path,
        cfg,
        failing_client,
        callbacks=ExifEditCallbacks(on_error=read_errors.append),
    )
    assert summary.export_file is not None
    assert summary.failed_count == 1
    rows = read_mapping_csv(summary.export_file)
    assert rows[0]["gps_state"] == GPS_STATE_UNKNOWN
    assert any(expected_substr in e for e in read_errors)


def test_export_gps_extreme_numeric_values_do_not_abort(tmp_path: Path) -> None:
    (tmp_path / "a.jpg").write_bytes(b"img")
    metadata = _gps_payload()
    metadata["EXIF:GPSLatitude"] = 10**400
    summary = export_gps(
        tmp_path,
        default_config(),
        _fake_client(metadata_by_name={"a.jpg": metadata}),
    )

    assert summary.export_file is not None
    row = read_mapping_csv(summary.export_file)[0]
    assert row["gps_state"] == GPS_STATE_INCOMPLETE
    assert row["gps_issue"] == "missing_latitude"


def test_exif_python_io_uses_extended_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.jpg").write_bytes(b"img")
    calls: list[Path] = []
    real_extended = exif_editor.extended_path

    def spy_extended(path: Path) -> Path:
        calls.append(path)
        return real_extended(path)

    monkeypatch.setattr(exif_editor, "extended_path", spy_extended)
    summary = export_gps(tmp_path, default_config(), _fake_client())

    assert summary.export_file is not None
    assert tmp_path in calls
    assert summary.mapping_file in calls
    assert summary.export_file in calls
    read_mapping_csv(summary.export_file)
    assert calls[-1] == summary.export_file


def test_strip_gps_scan_uses_extended_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.jpg").write_bytes(b"img")
    calls: list[Path] = []
    real_extended = exif_editor.extended_path

    def spy_extended(path: Path) -> Path:
        calls.append(path)
        return real_extended(path)

    monkeypatch.setattr(exif_editor, "extended_path", spy_extended)
    summary = strip_gps(tmp_path, default_config(), _fake_client())

    assert summary.skipped_no_gps_count == 1
    assert tmp_path in calls


def test_export_gps_empty_folder_and_cancellations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = default_config()

    # 1. Aucun candidat photo -> aucun fichier d'export créé
    (tmp_path / "notes.txt").write_text("txt", encoding="utf-8")
    empty_errors: list[str] = []
    empty_summary = export_gps(
        tmp_path,
        cfg,
        _fake_client(),
        callbacks=ExifEditCallbacks(on_error=empty_errors.append),
    )
    assert empty_summary.export_file is None
    assert empty_summary.skipped_unsupported_count == 1
    assert empty_summary.global_error == "Export GPS : aucun fichier n'a été créé."
    assert empty_summary.unprocessed_files == ()
    assert empty_errors == ["Export GPS : aucun fichier n'a été créé."]
    assert empty_summary.mapping_file.is_file()

    # 2. Annulation immédiate avant lecture -> aucun CSV créé
    (tmp_path / "a.jpg").write_bytes(b"img")
    cancel_errors: list[str] = []
    cancelled_summary = export_gps(
        tmp_path,
        cfg,
        _fake_client(),
        cancel_check=lambda: True,
        callbacks=ExifEditCallbacks(on_error=cancel_errors.append),
    )
    assert cancelled_summary.export_file is None
    assert cancelled_summary.global_error == ""
    assert cancelled_summary.unprocessed_files == ("a.jpg",)
    assert cancel_errors == ["Export GPS interrompu : aucun fichier n'a été créé."]

    # 3. Annulation pendant l'écriture CSV -> fichier partiel (en-tête seul) conservé
    partial_errors: list[str] = []
    cancel_state = {"flag": False}
    real_ensure = exif_editor.ensure_directory

    def ensure_and_cancel(path: Path) -> None:
        real_ensure(path)
        if path.name == "reports":
            cancel_state["flag"] = True

    monkeypatch.setattr(exif_editor, "ensure_directory", ensure_and_cancel)
    partial_summary = export_gps(
        tmp_path,
        cfg,
        _fake_client(metadata_by_name={"a.jpg": _gps_payload()}),
        cancel_check=lambda: cancel_state["flag"],
        callbacks=ExifEditCallbacks(on_error=partial_errors.append),
    )
    assert partial_summary.export_file is not None
    lines = partial_summary.export_file.read_text(encoding="utf-8-sig").splitlines()
    assert lines == [",".join(GPS_EXPORT_COLUMNS)]
    assert partial_errors == ["Export GPS interrompu : le CSV partiel reste exploitable."]


# ---------------------------------------------------------------------------
# Journal de traçabilité : append-only & bascule _v2
# ---------------------------------------------------------------------------


def test_journal_repairs_missing_newline_and_keeps_single_header(
    tmp_path: Path,
) -> None:
    cfg = default_config()
    prep = tmp_path / "_prep"
    prep.mkdir()
    journal_path = prep / JOURNAL_FILENAME
    # Simule un journal existant sans saut de ligne final.
    journal_path.write_bytes(
        ("\ufeff" + ",".join(MAPPING_COLUMNS) + "\r\n" + "t,old.jpg,strip_gps,a,b,done,").encode(
            "utf-8"
        )
    )
    (tmp_path / "a.jpg").write_bytes(b"img")

    summary = export_gps(tmp_path, cfg, _fake_client())

    assert summary.mapping_file == journal_path
    rows = read_mapping_csv(journal_path)
    assert [r["relative_path"] for r in rows] == ["old.jpg", "a.jpg"]


@pytest.mark.parametrize(
    "existing_bytes",
    [
        (
            "\ufefftimestamp,relative_path,operation,sha256_before,sha256_after,"
            "operation_result,operation_error\r\n"
            "2025-01-01T00:00:00+00:00,old.jpg,strip_gps,abc,def,done,\r\n"
        ).encode("utf-8"),
        b"col1,col2\r\n1,2\r\n",
        b"\xff\xfe\x00\x00corrupt",
    ],
)
def test_journal_redirects_to_v2_when_legacy_unknown_or_corrupt_header_exists(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    existing_bytes: bytes,
) -> None:
    cfg = default_config()
    prep = tmp_path / "_prep"
    prep.mkdir()
    legacy = prep / JOURNAL_FILENAME
    legacy.write_bytes(existing_bytes)
    (tmp_path / "a.jpg").write_bytes(b"img")

    with caplog.at_level("WARNING", logger="services.exif_editor"):
        summary = export_gps(tmp_path, cfg, _fake_client())

    assert summary.mapping_file.name == JOURNAL_FILENAME_V2
    assert legacy.read_bytes() == existing_bytes  # fichier existant intact
    with summary.mapping_file.open("r", encoding="utf-8-sig", newline="") as fh:
        header = tuple(next(csv.reader(fh)))
    assert header == MAPPING_COLUMNS
    assert any(r.levelname == "WARNING" and JOURNAL_FILENAME_V2 in r.message for r in caplog.records)


@pytest.mark.parametrize("existing_bytes", [b"", b"\xef\xbb\xbf"])
def test_journal_reinitializes_only_empty_or_bom_file(
    tmp_path: Path, existing_bytes: bytes
) -> None:
    prep = tmp_path / "_prep"
    prep.mkdir()
    journal_path = prep / JOURNAL_FILENAME
    journal_path.write_bytes(existing_bytes)
    (tmp_path / "a.jpg").write_bytes(b"img")

    summary = export_gps(tmp_path, default_config(), _fake_client())

    assert summary.mapping_file == journal_path
    assert journal_path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert [row["relative_path"] for row in read_mapping_csv(journal_path)] == ["a.jpg"]


@pytest.mark.parametrize("existing_bytes", [b"x", b"\xef\xbb"])
def test_journal_preserves_short_nonempty_primary_file(
    tmp_path: Path, existing_bytes: bytes
) -> None:
    prep = tmp_path / "_prep"
    prep.mkdir()
    primary = prep / JOURNAL_FILENAME
    primary.write_bytes(existing_bytes)
    (tmp_path / "a.jpg").write_bytes(b"img")

    summary = export_gps(tmp_path, default_config(), _fake_client())

    assert summary.mapping_file.name == JOURNAL_FILENAME_V2
    assert primary.read_bytes() == existing_bytes


def test_journal_appends_to_valid_v2(tmp_path: Path) -> None:
    prep = tmp_path / "_prep"
    prep.mkdir()
    primary = prep / JOURNAL_FILENAME
    primary.write_bytes(b"col1,col2\r\n1,2\r\n")
    alternate = prep / JOURNAL_FILENAME_V2
    alternate.write_text(
        "\ufeff" + ",".join(MAPPING_COLUMNS) + "\r\n"
        "t,old.jpg,strip_gps,a,b,done,\r\n",
        encoding="utf-8",
    )
    (tmp_path / "a.jpg").write_bytes(b"img")

    summary = export_gps(tmp_path, default_config(), _fake_client())

    assert summary.mapping_file == alternate
    assert [row["relative_path"] for row in read_mapping_csv(alternate)] == [
        "old.jpg",
        "a.jpg",
    ]


@pytest.mark.parametrize(
    "alternate_bytes",
    [
        b"col1,col2\r\n1,2\r\n",
        (
            "\ufefftimestamp,relative_path,operation,sha256_before,sha256_after,"
            "operation_result,operation_error\r\n"
        ).encode("utf-8"),
        b"\xff\xfe\x00\x00corrupt",
        b"x",
    ],
)
def test_journal_rejects_invalid_v2_without_modifying_files(
    tmp_path: Path, alternate_bytes: bytes
) -> None:
    prep = tmp_path / "_prep"
    prep.mkdir()
    primary_bytes = b"col1,col2\r\n1,2\r\n"
    primary = prep / JOURNAL_FILENAME
    primary.write_bytes(primary_bytes)
    alternate = prep / JOURNAL_FILENAME_V2
    alternate.write_bytes(alternate_bytes)
    (tmp_path / "a.jpg").write_bytes(b"img")

    with pytest.raises(ExifToolError, match=JOURNAL_FILENAME_V2):
        export_gps(tmp_path, default_config(), _fake_client())

    assert primary.read_bytes() == primary_bytes
    assert alternate.read_bytes() == alternate_bytes


def test_read_mapping_csv_handles_legacy_columns(tmp_path: Path) -> None:
    path = tmp_path / "journal.csv"
    path.write_text(
        "timestamp,relative_path,operation,sha256_before,sha256_after,"
        "operation_result,operation_error\n"
        "t,a.jpg,strip_gps,before,after,done,\n",
        encoding="utf-8",
    )
    rows = read_mapping_csv(path)
    assert rows[0]["sha256_before"] == "before"
    assert rows[0]["operation_result"] == RESULT_DONE


# ---------------------------------------------------------------------------
# strip_gps
# ---------------------------------------------------------------------------


def test_strip_gps_workflow_no_gps_residual_makernotes_and_stderr_priority(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = default_config()
    (tmp_path / "clean.jpg").write_bytes(b"clean")
    (tmp_path / "ok.tif").write_bytes(b"tiff-with-gps")
    (tmp_path / "maker.jpg").write_bytes(b"jpg-with-makernotes")
    (tmp_path / "raw.cr3").write_bytes(b"raw")

    stripped_files: set[str] = set()

    def read_handler(paths: list[Path], extra_args: tuple[str, ...]):
        assert "-gps:all" in extra_args and "-MakerNotes:all" in extra_args
        assert "-Error" in extra_args and "-Warning" in extra_args
        out: list[dict[str, Any]] = []
        for path in paths:
            name = path.name
            if name == "clean.jpg":
                out.append({"SourceFile": str(path)})
            elif name == "ok.tif":
                out.append(
                    {"SourceFile": str(path)}
                    if name in stripped_files
                    else {"SourceFile": str(path), **_gps_payload()}
                )
            elif name == "maker.jpg":
                if name in stripped_files:
                    out.append({"SourceFile": str(path), "MakerNotes:GPSCoordinates": "48,2"})
                else:
                    out.append(
                        {
                            "SourceFile": str(path),
                            "EXIF:GPSLatitude": 48.0,
                            "MakerNotes:GPSCoordinates": "48,2",
                        }
                    )
        return out

    def stay_handler(cmd: list[str]):
        target = Path(cmd[-1])
        stripped_files.add(target.name)
        target.write_bytes(target.read_bytes() + b"-edited")
        if target.name == "ok.tif":
            # Bruit + ligne vide + avertissement bénin tolérés lorsque l'effet est vérifié
            return StayOpenResult(
                output="1 image files updated",
                stderr="Tag 'XMP:Foo' is not defined\n\nnothing to do\nWarning: note mineure",
            )
        return StayOpenResult(output="1 image files updated", stderr="")

    client = _fake_client(
        read_handler=read_handler,
        stay_open_factory=lambda: FakeStayOpenProcess(handler=stay_handler),
    )

    fp_ok_before = compute_integrity_fingerprint(tmp_path / "ok.tif")
    with caplog.at_level("WARNING", logger="services.exif_editor"):
        summary = strip_gps(tmp_path, cfg, client)
    fp_ok_after = compute_integrity_fingerprint(tmp_path / "ok.tif")

    assert summary.operation == "strip_gps"
    assert summary.processed_count == 1        # ok.tif
    assert summary.skipped_no_gps_count == 1   # clean.jpg
    assert summary.skipped_unsupported_count == 1  # raw.cr3
    assert summary.failed_count == 1           # maker.jpg -> failed_residual_gps

    rows = {r["relative_path"]: r for r in read_mapping_csv(summary.mapping_file)}
    assert rows["raw.cr3"]["operation_result"] == RESULT_UNSUPPORTED
    assert rows["clean.jpg"]["operation_result"] == RESULT_NO_GPS
    assert rows["clean.jpg"]["fingerprint_before"] == ""
    assert rows["ok.tif"]["operation_result"] == RESULT_DONE
    assert rows["ok.tif"]["fingerprint_before"] == fp_ok_before
    assert rows["ok.tif"]["fingerprint_after"] == fp_ok_after
    assert rows["ok.tif"]["fingerprint_before"] != rows["ok.tif"]["fingerprint_after"]
    assert rows["ok.tif"]["operation_error"] == "Warning: note mineure"
    assert rows["maker.jpg"]["operation_result"] == RESULT_RESIDUAL_GPS
    assert "MakerNotes" in rows["maker.jpg"]["operation_error"]
    assert "intervention manuelle" in rows["maker.jpg"]["operation_error"]
    assert any("modifié malgré l'échec signalé" in r.message for r in caplog.records)

    cmd_ok = [
        c
        for s in client.stay_open_sessions
        for c in s.commands
        if "-overwrite_original" in c and Path(c[-1]).name == "ok.tif"
    ][-1]
    assert "-overwrite_original" in cmd_ok
    assert "-gps:all=" in cmd_ok
    assert "-XMP-exif:GPSLatitude=" in cmd_ok
    assert "-XMP-drone-dji:GpsLongtitude=" in cmd_ok
    assert "-XMP-drone-dji:AbsoluteAltitude=" in cmd_ok


def test_strip_gps_pre_read_errors_fail_only_affected_files(tmp_path: Path) -> None:
    for name in ("clean.jpg", "error.jpg", "ok.jpg", "omitted.jpg"):
        (tmp_path / name).write_bytes(f"data-{name}".encode())
    stripped: set[str] = set()

    def read_handler(paths: list[Path], _extra_args: tuple[str, ...]):
        out: list[dict[str, Any]] = []
        for path in paths:
            if path.name == "error.jpg":
                out.append(
                    {
                        "SourceFile": str(path),
                        "Error": "Cannot open file",
                        "EXIF:GPSLatitude": 48.0,
                    }
                )
            elif path.name == "omitted.jpg":
                continue
            elif path.name == "clean.jpg":
                out.append({"SourceFile": str(path)})
            elif path.name not in stripped:
                out.append({"SourceFile": str(path), "EXIF:GPSLatitude": 48.0})
            else:
                out.append({"SourceFile": str(path)})
        return out

    def stay_handler(cmd: list[str]):
        stripped.add(Path(cmd[-1]).name)
        return StayOpenResult(output="1 image files updated", stderr="")

    client = _fake_client(
        read_handler=read_handler,
        stay_open_factory=lambda: FakeStayOpenProcess(handler=stay_handler),
    )
    summary = strip_gps(tmp_path, default_config(), client)

    assert summary.processed_count == 1
    assert summary.skipped_no_gps_count == 1
    assert summary.failed_count == 2
    rows = {row["relative_path"]: row for row in read_mapping_csv(summary.mapping_file)}
    assert rows["clean.jpg"]["operation_result"] == RESULT_NO_GPS
    assert rows["ok.jpg"]["operation_result"] == RESULT_DONE
    for name in ("error.jpg", "omitted.jpg"):
        assert rows[name]["operation_result"] == RESULT_IO
        assert "lecture préalable" in rows[name]["operation_error"]
        assert rows[name]["fingerprint_before"] == ""
        assert rows[name]["fingerprint_after"] == ""
    write_commands = [
        c
        for s in client.stay_open_sessions
        for c in s.commands
        if "-overwrite_original" in c
    ]
    assert [Path(command[-1]).name for command in write_commands] == ["ok.jpg"]


def test_strip_gps_residual_truncates_many_tags_and_keeps_stderr_error(
    tmp_path: Path,
) -> None:
    cfg = default_config()
    (tmp_path / "many.jpg").write_bytes(b"img")

    residual_payload = {
        "SourceFile": str(tmp_path / "many.jpg"),
        **{f"EXIF:GPSExtraTag{i:02d}": f"v{i}" for i in range(8)},
        "EXIF:GPSLatitude": 48.0,
        "XMP-drone-dji:AbsoluteAltitude": 120.0,
    }
    client = _fake_client(
        read_handler=lambda paths, _args: [residual_payload for _ in paths],
        stay_open_factory=lambda: FakeStayOpenProcess(
            default_stderr="Error: write blocked\n"
        ),
    )

    summary = strip_gps(tmp_path, cfg, client)

    assert summary.failed_count == 1
    row = read_mapping_csv(summary.mapping_file)[0]
    assert row["operation_result"] == RESULT_RESIDUAL_GPS
    assert "Error: write blocked" in row["operation_error"]
    assert "(+4)" in row["operation_error"]
    assert len(row["operation_error"]) <= 200


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("GPSLatitude", True),
        ("gpslatitude", True),
        ("AbsoluteAltitude", True),
        ("absolutealtitude", True),
        ("ABSOLUTEALTITUDE", True),
        ("DateTimeOriginal", False),
    ],
)
def test_is_location_tag_is_case_insensitive(name: str, expected: bool) -> None:
    assert exif_editor._is_location_tag(name) is expected


@pytest.mark.parametrize(
    ("verify_behavior", "stderr", "expected_result", "expected_substr"),
    [
        ("json_error", "Error: Permission denied", RESULT_PERMISSION, "Permission denied"),
        ("json_error", "Warning: disque plein", RESULT_IO, "relecture impossible : Cannot open file"),
        ("json_error", "", RESULT_IO, "relecture impossible : Cannot open file"),
        ("clean", "Error: Permission denied", RESULT_PERMISSION, "Permission denied"),
        ("clean", "Error: bad tag", RESULT_OTHER, "bad tag"),
        ("raise_read", "Error: accès refusé", RESULT_PERMISSION, "vérification impossible"),
        ("raise_read", "", RESULT_IO, "vérification impossible : lecture KO"),
    ],
)
def test_strip_gps_classifies_stderr_and_verification_failures(
    tmp_path: Path,
    verify_behavior: str,
    stderr: str,
    expected_result: str,
    expected_substr: str,
) -> None:
    cfg = default_config()
    (tmp_path / "a.jpg").write_bytes(b"aaa")
    calls = 0

    def read_handler(paths: list[Path], _extra: tuple[str, ...]):
        nonlocal calls
        calls += 1
        if calls == 1:
            return [{"SourceFile": str(p), "EXIF:GPSLatitude": 1.0} for p in paths]
        if verify_behavior == "json_error":
            return [{"SourceFile": str(p), "Error": "Cannot open file"} for p in paths]
        if verify_behavior == "raise_read":
            raise ExifToolError("lecture KO")
        return [{"SourceFile": str(p)} for p in paths]

    client = _fake_client(
        read_handler=read_handler,
        stay_open_factory=lambda: FakeStayOpenProcess(default_stderr=stderr),
    )

    summary = strip_gps(tmp_path, cfg, client)

    assert summary.failed_count == 1
    row = read_mapping_csv(summary.mapping_file)[0]
    assert row["operation_result"] == expected_result
    assert expected_substr in row["operation_error"]


@pytest.mark.parametrize("operation", ["strip_gps", "strip_all"])
@pytest.mark.parametrize("post_payload", ["empty", "missing_source", "wrong_source"])
def test_strip_post_read_requires_matching_source_file(
    tmp_path: Path, operation: str, post_payload: str
) -> None:
    (tmp_path / "a.jpg").write_bytes(b"data")
    calls = 0

    def read_handler(paths: list[Path], _extra_args: tuple[str, ...]):
        nonlocal calls
        calls += 1
        if calls == 1:
            if operation == "strip_gps":
                return [
                    {"SourceFile": str(path), "EXIF:GPSLatitude": 48.0}
                    for path in paths
                ]
            return [{"SourceFile": str(path)} for path in paths]
        if post_payload == "empty":
            return []
        if post_payload == "missing_source":
            return [{"Make": "Canon"}]
        return [{"SourceFile": str(tmp_path / "other.jpg")}]

    client = _fake_client(read_handler=read_handler)
    operation_fn = strip_gps if operation == "strip_gps" else strip_all
    summary = operation_fn(tmp_path, default_config(), client)

    assert summary.processed_count == 0
    assert summary.failed_count == 1
    row = read_mapping_csv(summary.mapping_file)[0]
    assert row["operation_result"] == RESULT_IO
    assert "SourceFile" in row["operation_error"]


def test_strip_gps_timeout_on_verify_restarts_once_and_continues(
    tmp_path: Path,
) -> None:
    cfg = default_config()
    cfg["exiftool"]["read_workers"] = 1
    cfg["exiftool"]["write_workers"] = 1
    for name in ("a.jpg", "b.jpg"):
        (tmp_path / name).write_bytes(f"data-{name}".encode())

    calls = 0

    def read_handler(paths: list[Path], _extra: tuple[str, ...]):
        nonlocal calls
        calls += 1
        if calls == 1:
            return [{"SourceFile": str(p), "EXIF:GPSLatitude": 48.0} for p in paths]
        if calls == 2:
            raise ExifToolTimeoutError("timeout relecture")
        return [{"SourceFile": str(p)} for p in paths]

    class _StopErrorProcess(FakeStayOpenProcess):
        def stop(self) -> None:
            super().stop()
            raise ExifToolError("déjà arrêté")

    session_idx = 0

    def make_process():
        nonlocal session_idx
        session_idx += 1
        return _StopErrorProcess() if session_idx == 1 else FakeStayOpenProcess()

    client = _fake_client(read_handler=read_handler, stay_open_factory=make_process)
    summary = strip_gps(tmp_path, cfg, client)

    assert len(client.stay_open_sessions) == 2
    assert summary.failed_count == 1
    assert summary.processed_count == 1
    rows = read_mapping_csv(summary.mapping_file)
    assert [r["operation_result"] for r in rows] == [RESULT_IO, RESULT_DONE]
    assert rows[0]["operation_error"] == "exiftool_timeout"
    assert rows[0]["fingerprint_after"]


def test_strip_gps_timeout_restarts_once_and_continues(tmp_path: Path) -> None:
    cfg = default_config()
    cfg["exiftool"]["read_workers"] = 1
    cfg["exiftool"]["write_workers"] = 1
    for name in ("a.jpg", "b.jpg"):
        (tmp_path / name).write_bytes(f"data-{name}".encode())

    calls = 0

    def read_handler(paths: list[Path], _extra: tuple[str, ...]):
        nonlocal calls
        calls += 1
        if calls == 1:
            return [{"SourceFile": str(p), "EXIF:GPSLatitude": 48.0} for p in paths]
        return [{"SourceFile": str(p)} for p in paths]

    def make_process():
        def handler(cmd: list[str]):
            if Path(cmd[-1]).name == "a.jpg":
                raise ExifToolTimeoutError("timeout écriture")
            return StayOpenResult(output="1 image files updated", stderr="")

        return FakeStayOpenProcess(handler=handler)

    client = _fake_client(read_handler=read_handler, stay_open_factory=make_process)
    summary = strip_gps(tmp_path, cfg, client)

    assert len(client.stay_open_sessions) == 2
    assert summary.failed_count == 1
    assert summary.processed_count == 1
    rows = read_mapping_csv(summary.mapping_file)
    assert [r["operation_result"] for r in rows] == [RESULT_IO, RESULT_DONE]
    assert rows[0]["operation_error"] == "exiftool_timeout"
    assert rows[0]["fingerprint_after"]


def test_strip_gps_timeout_stops_on_second_timeout(tmp_path: Path) -> None:
    cfg = default_config()
    cfg["exiftool"]["read_workers"] = 1
    cfg["exiftool"]["write_workers"] = 1
    for name in ("p1.jpg", "p2.jpg", "p3.jpg"):
        (tmp_path / name).write_bytes(f"data-{name}".encode())

    attempts = 0

    def read_handler(paths: list[Path], _extra: tuple[str, ...]):
        return [{"SourceFile": str(p), "EXIF:GPSLatitude": 48.0} for p in paths]

    def make_process():
        def handler(cmd: list[str]):
            nonlocal attempts
            attempts += 1
            if Path(cmd[-1]).name in ("p1.jpg", "p2.jpg"):
                raise ExifToolTimeoutError("timeout")
            return StayOpenResult(output="1 image files updated", stderr="")

        return FakeStayOpenProcess(handler=handler)

    client = _fake_client(read_handler=read_handler, stay_open_factory=make_process)
    errors: list[str] = []
    summary = strip_gps(
        tmp_path, cfg, client, callbacks=ExifEditCallbacks(on_error=errors.append)
    )

    assert attempts == 2
    assert len(client.stay_open_sessions) == 2
    assert summary.failed_count == 2
    assert summary.processed_count == 0
    assert summary.global_error
    assert summary.unprocessed_files == ("p3.jpg",)
    rows = read_mapping_csv(summary.mapping_file)
    assert [r["relative_path"] for r in rows] == ["p1.jpg", "p2.jpg"]
    assert all(
        r["operation_result"] == RESULT_IO and r["operation_error"] == "exiftool_timeout"
        for r in rows
    )
    assert all(r["fingerprint_after"] for r in rows)
    assert any("interrompue" in e for e in errors)


def test_strip_gps_restarts_after_mid_batch_process_crash_and_stops_if_restart_fails(
    tmp_path: Path,
) -> None:
    cfg = default_config()
    cfg["exiftool"]["read_workers"] = 1
    cfg["exiftool"]["write_workers"] = 1
    for name in ("a.jpg", "b.jpg"):
        (tmp_path / name).write_bytes(f"data-{name}".encode())

    calls = 0

    def read_handler(paths: list[Path], _extra: tuple[str, ...]):
        nonlocal calls
        calls += 1
        if calls == 1:
            return [{"SourceFile": str(p), "EXIF:GPSLatitude": 48.0} for p in paths]
        return [{"SourceFile": str(p)} for p in paths]

    # 1. Crash sur a.jpg -> relance -> b.jpg réussit
    def make_recovering_process():
        def handler(cmd: list[str]):
            if Path(cmd[-1]).name == "a.jpg":
                # Retourner une exception amène FakeStayOpenProcess à passer _running = False.
                return ExifToolError("x" * 300)
            return StayOpenResult(output="1 image files updated", stderr="")

        return FakeStayOpenProcess(handler=handler)

    client_ok = _fake_client(
        read_handler=read_handler, stay_open_factory=make_recovering_process
    )
    summary_ok = strip_gps(tmp_path, cfg, client_ok)

    assert len(client_ok.stay_open_sessions) == 2
    rows_ok = read_mapping_csv(summary_ok.mapping_file)
    assert [r["operation_result"] for r in rows_ok] == [RESULT_OTHER, RESULT_DONE]
    assert len(rows_ok[0]["operation_error"]) == 200

    # 2. Crash sur a.jpg ET échec du redémarrage de la session -> arrêt propre avant b.jpg
    session_num = 0

    def make_unrecoverable_process():
        nonlocal session_num
        session_num += 1
        proc = FakeStayOpenProcess(handler=lambda _cmd: ExifToolError("crash"))
        if session_num > 1:
            def _fail_start() -> None:
                raise ExifToolError("relance impossible")

            proc.start = _fail_start  # type: ignore[method-assign]
        return proc

    calls = 0
    errors: list[str] = []
    client_fail = _fake_client(
        read_handler=read_handler, stay_open_factory=make_unrecoverable_process
    )
    summary_fail = strip_gps(
        tmp_path, cfg, client_fail, callbacks=ExifEditCallbacks(on_error=errors.append)
    )
    assert summary_fail.failed_count == 1
    assert any("interrompue" in e for e in errors)


def test_strip_gps_start_failure_pre_read_failure_and_cancellations(
    tmp_path: Path,
) -> None:
    cfg = default_config()
    (tmp_path / "a.jpg").write_bytes(b"aaa")
    (tmp_path / "b.jpg").write_bytes(b"bbb")

    # 1. Échec au démarrage de -stay_open
    def make_fail_start():
        proc = FakeStayOpenProcess()

        def _fail_start() -> None:
            raise ExifToolError("démarrage impossible")

        proc.start = _fail_start  # type: ignore[method-assign]
        return proc

    start_err_client = _fake_client(stay_open_factory=make_fail_start)
    start_errors: list[str] = []
    s_start = strip_gps(
        tmp_path, cfg, start_err_client, callbacks=ExifEditCallbacks(on_error=start_errors.append)
    )
    assert s_start.processed_count == 0
    assert s_start.global_error == "ExifTool indisponible : opération annulée"
    assert s_start.unprocessed_files == ("a.jpg", "b.jpg")
    assert start_errors == ["ExifTool indisponible : opération annulée"]

    # 2. Échec lors de la lecture préalable
    pre_read_client = _fake_client(
        read_handler=lambda *_a: (_ for _ in ()).throw(ExifToolTimeoutError("timeout pré-lecture"))
    )
    pre_errors: list[str] = []
    s_pre = strip_gps(
        tmp_path, cfg, pre_read_client, callbacks=ExifEditCallbacks(on_error=pre_errors.append)
    )
    assert s_pre.processed_count == 0
    assert "Lecture préalable impossible" in s_pre.global_error
    assert s_pre.unprocessed_files == ("a.jpg", "b.jpg")
    assert "Lecture préalable impossible" in pre_errors[0]

    # 3. Annulation avant écriture (après la pré-lecture)
    pre_ok_client = _fake_client(
        read_handler=lambda paths, _a: [{"SourceFile": str(p), "EXIF:GPSLatitude": 1.0} for p in paths]
    )
    cancel_before_write_errors: list[str] = []
    s_cancel_before = strip_gps(
        tmp_path,
        cfg,
        pre_ok_client,
        cancel_check=lambda: len(pre_ok_client.read_calls) >= 1,
        callbacks=ExifEditCallbacks(on_error=cancel_before_write_errors.append),
    )
    assert s_cancel_before.processed_count == 0
    assert s_cancel_before.global_error == ""
    assert s_cancel_before.unprocessed_files == ("a.jpg", "b.jpg")
    assert pre_ok_client.stay_open_sessions[0].commands == []
    assert any("interrompue" in e for e in cancel_before_write_errors)

    # 4. Annulation entre deux fichiers pendant les écritures
    done: list[str] = []
    calls = 0

    def read_between(paths: list[Path], _a: tuple[str, ...]):
        nonlocal calls
        calls += 1
        if calls == 1:
            return [{"SourceFile": str(p), "EXIF:GPSLatitude": 1.0} for p in paths]
        return [{"SourceFile": str(p)} for p in paths]

    between_client = _fake_client(read_handler=read_between)
    cfg_serial = default_config()
    cfg_serial["exiftool"]["read_workers"] = 1
    cfg_serial["exiftool"]["write_workers"] = 1
    s_between = strip_gps(
        tmp_path,
        cfg_serial,
        between_client,
        cancel_check=lambda: len(done) >= 1,
        callbacks=ExifEditCallbacks(on_file_processed=lambda rel, *_: done.append(rel)),
    )
    rows = read_mapping_csv(s_between.mapping_file)
    assert [r["relative_path"] for r in rows] == ["a.jpg"]
    assert s_between.processed_count == 1
    assert s_between.global_error == ""
    assert s_between.unprocessed_files == ("b.jpg",)


def test_strip_gps_unavailable_fingerprint_writes_empty_strings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = default_config()
    (tmp_path / "a.jpg").write_bytes(b"aaa")
    calls = 0

    def read_handler(paths: list[Path], _extra: tuple[str, ...]):
        nonlocal calls
        calls += 1
        return (
            [{"SourceFile": str(p), "EXIF:GPSLatitude": 1.0} for p in paths]
            if calls == 1
            else [{"SourceFile": str(p)} for p in paths]
        )

    monkeypatch.setattr(exif_editor, "compute_integrity_fingerprint", lambda _p: None)
    client = _fake_client(read_handler=read_handler)

    with caplog.at_level("WARNING", logger="services.exif_editor"):
        summary = strip_gps(tmp_path, cfg, client)

    row = read_mapping_csv(summary.mapping_file)[0]
    assert row["operation_result"] == RESULT_DONE
    assert row["fingerprint_before"] == ""
    assert row["fingerprint_after"] == ""
    assert any("empreinte partielle indisponible" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# strip_all : ICC, familles non descriptives, JPEG uniquement
# ---------------------------------------------------------------------------


def test_strip_all_preserves_icc_detects_icc_loss_and_ignores_tiff(
    tmp_path: Path,
) -> None:
    cfg = default_config()
    (tmp_path / "keep_icc.jpg").write_bytes(b"jpg1")
    (tmp_path / "no_icc_before.jpg").write_bytes(b"jpg2")
    (tmp_path / "lose_icc.jpg").write_bytes(b"jpg3")
    (tmp_path / "residual_exif.jpg").write_bytes(b"jpg4")
    (tmp_path / "read_err.jpg").write_bytes(b"jpg5")
    (tmp_path / "image.tif").write_bytes(b"tiff")

    cleaned: set[str] = set()

    def read_handler(paths: list[Path], extra_args: tuple[str, ...]):
        assert "-Error" in extra_args and "-Warning" in extra_args
        out: list[dict[str, Any]] = []
        for path in paths:
            name = path.name
            if "-ICC_Profile:all" in extra_args:
                if name == "no_icc_before.jpg":
                    out.append({"SourceFile": str(path), "ICC_Profile:ProfileDescription": "undef"})
                else:
                    out.append({"SourceFile": str(path), "ICC_Profile:ProfileDescription": "sRGB"})
            elif "-all" in extra_args:
                if name == "keep_icc.jpg" and name in cleaned:
                    out.append(
                        {
                            "SourceFile": str(path),
                            "File:ImageWidth": 100,
                            "JFIF:JFIFVersion": "1.01",
                            "APP14:Adobe": 100,
                            "Composite:ImageSize": "100x50",
                            "ExifTool:ExifToolVersion": 12.76,
                            "ICC_Profile:ProfileDescription": "sRGB",
                        }
                    )
                elif name == "no_icc_before.jpg" and name in cleaned or name == "lose_icc.jpg" and name in cleaned:
                    out.append({"SourceFile": str(path), "File:ImageWidth": 100})
                elif name == "residual_exif.jpg" and name in cleaned:
                    out.append(
                        {
                            "SourceFile": str(path),
                            "ICC_Profile:ProfileDescription": "sRGB",
                            "XMP:Creator": "Alice",
                        }
                    )
                elif name == "read_err.jpg" and name in cleaned:
                    out.append({"SourceFile": str(path), "Error": "corrompu"})
                else:
                    out.append({"SourceFile": str(path)})
        return out

    def stay_handler(cmd: list[str]):
        assert "-overwrite_original" in cmd
        assert "-all=" in cmd and "--ICC_Profile:all" in cmd
        target = Path(cmd[-1])
        cleaned.add(target.name)
        target.write_bytes(target.read_bytes() + b"-stripped")
        return StayOpenResult(output="1 image files updated", stderr="")

    client = _fake_client(
        read_handler=read_handler,
        stay_open_factory=lambda: FakeStayOpenProcess(handler=stay_handler),
    )

    summary = strip_all(tmp_path, cfg, client)

    assert summary.operation == "strip_all"
    assert summary.processed_count == 2          # keep_icc.jpg + no_icc_before.jpg
    assert summary.skipped_unsupported_count == 1  # image.tif
    assert summary.failed_count == 3             # lose_icc + residual_exif + read_err

    rows = {r["relative_path"]: r for r in read_mapping_csv(summary.mapping_file)}
    assert rows["image.tif"]["operation_result"] == RESULT_UNSUPPORTED
    assert rows["keep_icc.jpg"]["operation_result"] == RESULT_DONE
    assert rows["no_icc_before.jpg"]["operation_result"] == RESULT_DONE
    assert rows["lose_icc.jpg"]["operation_result"] == RESULT_ICC_LOST
    assert rows["residual_exif.jpg"]["operation_result"] == RESULT_OTHER
    assert "XMP:Creator" in rows["residual_exif.jpg"]["operation_error"]
    assert rows["read_err.jpg"]["operation_result"] == RESULT_IO
    assert "corrompu" in rows["read_err.jpg"]["operation_error"]


def test_strip_all_pre_read_errors_fail_without_writing(tmp_path: Path) -> None:
    for name in ("error.jpg", "ok.jpg", "omitted.jpg"):
        (tmp_path / name).write_bytes(f"data-{name}".encode())

    def read_handler(paths: list[Path], extra_args: tuple[str, ...]):
        out: list[dict[str, Any]] = []
        for path in paths:
            if path.name == "omitted.jpg" and "-ICC_Profile:all" in extra_args:
                continue
            if path.name == "error.jpg":
                out.append(
                    {
                        "SourceFile": str(path),
                        "Error": "Cannot open file",
                        "ICC_Profile:ProfileDescription": "sRGB",
                    }
                )
            else:
                out.append(
                    {
                        "SourceFile": str(path),
                        "ICC_Profile:ProfileDescription": "sRGB",
                    }
                )
        return out

    client = _fake_client(read_handler=read_handler)
    summary = strip_all(tmp_path, default_config(), client)

    assert summary.processed_count == 1
    assert summary.failed_count == 2
    rows = {row["relative_path"]: row for row in read_mapping_csv(summary.mapping_file)}
    assert rows["ok.jpg"]["operation_result"] == RESULT_DONE
    for name in ("error.jpg", "omitted.jpg"):
        assert rows[name]["operation_result"] == RESULT_IO
        assert "lecture préalable" in rows[name]["operation_error"]
        assert rows[name]["fingerprint_before"] == ""
        assert rows[name]["fingerprint_after"] == ""
    write_commands = [
        c
        for s in client.stay_open_sessions
        for c in s.commands
        if "-overwrite_original" in c
    ]
    assert [Path(command[-1]).name for command in write_commands] == ["ok.jpg"]


def test_strip_all_pre_read_failure_and_no_supported_files(tmp_path: Path) -> None:
    cfg = default_config()

    # 1. Aucun JPEG écrivable (seulement TIFF) -> pas de lecture EXIF inutile
    (tmp_path / "only.tif").write_bytes(b"tiff")
    empty_client = _fake_client()
    s_empty_gps = strip_gps(tmp_path, cfg, _fake_client())
    assert s_empty_gps.processed_count == 0
    s_empty_all = strip_all(tmp_path, cfg, empty_client)
    assert s_empty_all.skipped_unsupported_count == 1
    assert empty_client.read_calls == []

    # 2. Échec lors de la pré-lecture ICC -> arrêt propre
    (tmp_path / "a.jpg").write_bytes(b"jpg")
    errors: list[str] = []
    client = _fake_client(
        read_handler=lambda *_a: (_ for _ in ()).throw(ExifToolError("icc illisible"))
    )
    summary = strip_all(
        tmp_path, cfg, client, callbacks=ExifEditCallbacks(on_error=errors.append)
    )
    assert summary.processed_count == 0
    assert "Lecture préalable impossible" in summary.global_error
    assert summary.unprocessed_files == ("only.tif", "a.jpg")
    assert errors and "Lecture préalable impossible" in errors[0]


# ---------------------------------------------------------------------------
# has_existing_gps_export & lecture CSV
# ---------------------------------------------------------------------------


def test_session_constructor_failure_closes_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    close_calls: list[int] = []
    original_close = exif_editor._MappingJournal.close

    def tracked_close(self) -> None:
        close_calls.append(1)
        original_close(self)

    monkeypatch.setattr(exif_editor._MappingJournal, "close", tracked_close)
    client = _fake_client()
    client.stay_open = lambda: (_ for _ in ()).throw(ExifToolError("start impossible"))

    with pytest.raises(ExifToolError, match="start impossible"):
        strip_gps(tmp_path, default_config(), client)

    assert close_calls == [1]


def test_session_close_error_still_closes_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.jpg").write_bytes(b"img")
    close_calls: list[int] = []
    original_close = exif_editor._MappingJournal.close

    def tracked_close(self) -> None:
        close_calls.append(1)
        original_close(self)

    monkeypatch.setattr(exif_editor._MappingJournal, "close", tracked_close)
    process = FakeStayOpenProcess()

    def failing_stop() -> None:
        raise ExifToolError("stop impossible")

    monkeypatch.setattr(process, "stop", failing_stop)
    client = _fake_client(stay_open_factory=lambda: process)

    with pytest.raises(ExifToolError, match="stop impossible"):
        strip_gps(tmp_path, default_config(), client)

    assert close_calls == [1]


def test_journal_close_error_propagates_without_active_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = exif_editor._MappingJournal(tmp_path / "journal.csv")
    journal.open()

    def fail_fsync(_fd: int) -> None:
        raise OSError("fsync impossible")

    monkeypatch.setattr(exif_editor.os, "fsync", fail_fsync)
    with pytest.raises(OSError, match="fsync impossible"):
        journal.close()


def test_journal_close_error_is_suppressed_only_during_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = exif_editor._MappingJournal(tmp_path / "journal.csv")
    journal.open()

    def fail_fsync(_fd: int) -> None:
        raise OSError("fsync impossible")

    monkeypatch.setattr(exif_editor.os, "fsync", fail_fsync)
    with pytest.raises(RuntimeError, match="erreur initiale"):
        try:
            raise RuntimeError("erreur initiale")
        finally:
            journal.close()


def test_restart_after_failed_stop_keeps_old_process_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _fake_client()
    session = exif_editor._StayOpenSession(client, lambda: False)
    session.start()
    old_process = session._process
    original_stop = old_process.stop

    def failing_stop() -> None:
        raise ExifToolError("stop impossible")

    monkeypatch.setattr(old_process, "stop", failing_stop)

    try:
        assert session.restart_after_timeout() is False
        assert session._process is old_process
        assert len(client.stay_open_sessions) == 1
    finally:
        monkeypatch.setattr(old_process, "stop", original_stop)
        session.close()


def test_has_existing_gps_export_selection_and_exclusions(tmp_path: Path) -> None:
    cfg = default_config()
    assert has_existing_gps_export(tmp_path, cfg) is None

    reports = tmp_path / "_prep" / "reports"
    reports.mkdir(parents=True)

    # 1. CSV ne contenant que absent/unknown ou corrompu -> ignoré
    only_absent = reports / "geolocalisation_ds_2026-01-01-10-00-00.csv"
    only_absent.write_text(
        "\ufeffrelative_path,gps_state\r\na.jpg,absent\r\nb.jpg,unknown\r\n",
        encoding="utf-8",
    )
    corrupt = reports / "geolocalisation_corrupt.csv"
    corrupt.write_bytes(b"\xff\xfe\x00")
    assert has_existing_gps_export(tmp_path, cfg) is None

    # 2. CSV valide dans un ancien dossier archivé _prep_2026-01-01/reports/
    archived_reports = tmp_path / "_prep_2026-01-01" / "reports"
    archived_reports.mkdir(parents=True)
    older = archived_reports / "geolocalisation_ds_2026-01-01-11-00-00.csv"
    older.write_text(
        "\ufeffrelative_path,gps_state\r\na.jpg,ok\r\n",
        encoding="utf-8",
    )
    os.utime(older, ns=(1_000_000_000, 1_000_000_000))
    assert has_existing_gps_export(tmp_path, cfg) == older

    # 3. Export sans colonne gps_state -> considéré comme valide
    no_state = reports / "geolocalisation_legacy_nostate.csv"
    no_state.write_text("\ufeffa,b\r\n1,2\r\n", encoding="utf-8")
    os.utime(no_state, ns=(1_500_000_000, 1_500_000_000))
    assert has_existing_gps_export(tmp_path, cfg) == no_state

    # 4. Export plus récent exif_gps*.csv dans _prep/ -> sélectionné par mtime_ns
    newer = tmp_path / "_prep" / "exif_gps_legacy.csv"
    newer.write_text(
        "\ufeffrelative_path,gps_state\r\na.jpg,incomplete\r\n",
        encoding="utf-8",
    )
    os.utime(newer, ns=(2_000_000_000, 2_000_000_000))
    assert has_existing_gps_export(tmp_path, cfg) == newer

    # 5. Export au format horodaté courant dans reports/ -> détecté par préfixe
    stamped = reports / "geolocalisation_ds_2026-12-25_12h54m44s.csv"
    stamped.write_text(
        "\ufeffrelative_path,gps_state\r\na.jpg,ok\r\n",
        encoding="utf-8",
    )
    os.utime(stamped, ns=(2_500_000_000, 2_500_000_000))
    assert has_existing_gps_export(tmp_path, cfg) == stamped


def test_write_supported_files_reports_access_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    good = tmp_path / "a.jpg"
    good.write_bytes(b"img")
    secret = tmp_path / "secret.jpg"
    secret.write_bytes(b"img")
    real_lstat = os.lstat

    def fake_lstat(path):
        if Path(path) == secret:
            raise PermissionError("accès refusé")
        return real_lstat(path)

    monkeypatch.setattr(exif_editor.os, "lstat", fake_lstat)
    with caplog.at_level("WARNING", logger="services.exif_editor"):
        supported, unsupported = exif_editor._write_supported_files(
            tmp_path, exif_editor.GPS_WRITE_EXTENSIONS
        )

    assert supported == [good]
    assert unsupported == []
    assert "accès impossible" in caplog.text


def test_gps_read_candidates_records_access_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = tmp_path / "a.jpg"
    good.write_bytes(b"img")
    secret = tmp_path / "secret.jpg"
    secret.write_bytes(b"img")
    real_lstat = os.lstat

    def fake_lstat(path):
        if Path(path) == secret:
            raise PermissionError("accès refusé")
        return real_lstat(path)

    monkeypatch.setattr(exif_editor.os, "lstat", fake_lstat)
    candidates, excluded = exif_editor._gps_read_candidates(tmp_path)

    assert candidates == [good]
    excluded_by_path = dict(excluded)
    assert secret in excluded_by_path
    assert "accès impossible" in excluded_by_path[secret]


def test_read_gps_csv_filters_absent_unknown_and_empty_paths(tmp_path: Path) -> None:
    path = tmp_path / "gps.csv"
    path.write_text(
        ",".join(GPS_EXPORT_COLUMNS)
        + "\n"
        + "d,t,a.jpg,,ok,,,,,,,,,,,,\n"
        + "d,t,b.jpg,,absent,,,,,,,,,,,,\n"
        + "d,t,c.jpg,,unknown,,,,,,,,,,,,\n"
        + "d,t,d.jpg,,incomplete,,,,,,,,,,,,\n"
        + ",t,,,,,,,,,,,,,,,\n",
        encoding="utf-8",
    )
    rows = read_gps_csv(path)
    assert set(rows) == {"a.jpg", "d.jpg"}
    assert rows["d.jpg"]["gps_state"] == GPS_STATE_INCOMPLETE



# ---------------------------------------------------------------------------
# Parallélisme Lot 2 : vérification sur -stay_open et budget global de relance
# ---------------------------------------------------------------------------


def test_strip_gps_parallel_workers_really_parallel_and_complete_journal(
    tmp_path: Path,
) -> None:
    import threading
    import time

    count = 40
    for i in range(count):
        (tmp_path / f"f{i:03d}.jpg").write_bytes(f"img-{i}".encode())

    lock = threading.Lock()
    stripped: set[str] = set()
    active_writes = 0
    peak_writes = 0

    def read_handler(paths: list[Path], _args: tuple[str, ...]):
        out = []
        with lock:
            for p in paths:
                if p.name in stripped:
                    out.append({"SourceFile": str(p)})
                else:
                    out.append(
                        {
                            "SourceFile": str(p),
                            "EXIF:GPSLatitude": 48.0,
                            "EXIF:GPSLongitude": 2.0,
                        }
                    )
        return out

    def stay_handler(cmd: list[str]):
        nonlocal active_writes, peak_writes
        target = Path(cmd[-1])
        with lock:
            active_writes += 1
            peak_writes = max(peak_writes, active_writes)
        try:
            time.sleep(0.015)
            with lock:
                stripped.add(target.name)
            return StayOpenResult(output="1 image files updated", stderr="")
        finally:
            with lock:
                active_writes -= 1

    client = _fake_client(
        read_handler=read_handler,
        stay_open_factory=lambda: FakeStayOpenProcess(handler=stay_handler),
    )
    cfg = default_config()
    cfg["exiftool"]["write_workers"] = 4
    cfg["exiftool"]["read_workers"] = 1

    summary = strip_gps(tmp_path, cfg, client)
    assert summary.processed_count == count
    assert summary.failed_count == 0
    assert summary.unprocessed_files == ()
    assert summary.global_error == ""
    assert peak_writes > 1

    journal_rows = read_mapping_csv(summary.mapping_file)
    rel_paths = [r["relative_path"] for r in journal_rows]
    assert len(rel_paths) == count
    assert len(set(rel_paths)) == count
    assert all(r["operation_result"] == RESULT_DONE for r in journal_rows)


def test_strip_gps_parallel_global_restart_budget_is_bounded(
    tmp_path: Path,
) -> None:
    count = 10
    for i in range(count):
        (tmp_path / f"t{i:02d}.jpg").write_bytes(f"t-{i}".encode())

    def read_handler(paths: list[Path], _args: tuple[str, ...]):
        return [{"SourceFile": str(p), "EXIF:GPSLatitude": 1.0} for p in paths]

    def stay_handler(cmd: list[str]):
        raise ExifToolTimeoutError("timeout permanent")

    client = _fake_client(
        read_handler=read_handler,
        stay_open_factory=lambda: FakeStayOpenProcess(handler=stay_handler),
    )
    cfg = default_config()
    cfg["exiftool"]["write_workers"] = 3
    cfg["exiftool"]["read_workers"] = 1

    summary = strip_gps(tmp_path, cfg, client)
    assert summary.global_error != ""
    assert "interrompue" in summary.global_error
    assert summary.processed_count == 0

    journal_rows = read_mapping_csv(summary.mapping_file)
    handled = {r["relative_path"] for r in journal_rows}
    assert len(handled) == len(journal_rows)
    unprocessed = set(summary.unprocessed_files)
    assert handled.isdisjoint(unprocessed)
    assert handled | unprocessed == {f"t{i:02d}.jpg" for i in range(count)}
    write_sessions = [
        s
        for s in client.stay_open_sessions
        if any("-overwrite_original" in c for c in getattr(s, "commands", []))
    ]
    assert len(write_sessions) <= 4


def test_export_gps_parallel_matches_serial_output(tmp_path: Path) -> None:
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    for folder in (dir_a, dir_b):
        folder.mkdir()
        for i in range(35):
            (folder / f"g{i:02d}.jpg").write_bytes(f"x-{i}".encode())

    def make_client():
        metadata = {}
        for i in range(35):
            if i % 5 == 0:
                metadata[f"g{i:02d}.jpg"] = {
                    "GPSLatitude": 45.123456,
                    "GPSLongitude": 5.123456,
                    "Make": "Canon",
                    "Model": "R5",
                }
            elif i % 5 == 1:
                metadata[f"g{i:02d}.jpg"] = {"GPSAltitude": 12.0}
            else:
                metadata[f"g{i:02d}.jpg"] = {"Make": "Nikon"}
        return _fake_client(metadata_by_name=metadata, batch_size=7)

    cfg_a = default_config()
    cfg_a["exiftool"]["read_workers"] = 1
    cfg_b = default_config()
    cfg_b["exiftool"]["read_workers"] = 4

    s_a = export_gps(dir_a, cfg_a, make_client())
    s_b = export_gps(dir_b, cfg_b, make_client())
    assert s_a.export_file is not None and s_b.export_file is not None

    def data_rows(path: Path) -> list[list[str]]:
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            raw = list(csv.reader(fh))
        # Colonnes 0 (dataset) et 1 (exported_at) exclues de la comparaison.
        return [r[2:] for r in raw]

    assert data_rows(s_a.export_file) == data_rows(s_b.export_file)

    j_a = {
        r["relative_path"]: {k: v for k, v in r.items() if k != "timestamp"}
        for r in read_mapping_csv(s_a.mapping_file)
    }
    j_b = {
        r["relative_path"]: {k: v for k, v in r.items() if k != "timestamp"}
        for r in read_mapping_csv(s_b.mapping_file)
    }
    assert j_a == j_b


@pytest.mark.skipif(
    __import__(
        "readers.exiftool_client", fromlist=["find_exiftool"]
    ).find_exiftool() is None,
    reason="ExifTool embarqué absent",
)
def test_strip_gps_real_exiftool_spawns_no_process_per_file_for_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from PIL import Image

    from readers import exiftool_client as client_mod
    from readers.exiftool_client import find_exiftool

    n_files = 24
    paths = []
    for i in range(n_files):
        p = tmp_path / f"real_{i:02d}.jpg"
        Image.new("RGB", (48, 32), (100, 120, 140)).save(p, quality=85)
        paths.append(p)

    client = exif_editor.ExifToolClient.from_config({})
    assert client.available and find_exiftool() is not None

    # Injection initiale du même tag GPS sur les 24 fichiers en UNE seule commande.
    client.run_write_batch([
        [
            "-charset", "filename=utf8", "-overwrite_original",
            "-GPSLatitude=44.8378", "-GPSLongitude=-0.5792",
            *[str(p) for p in paths],
        ]
    ])
    pre = client.read_json_batch(
        [paths[0]], extra_args=["-GPSLatitude", "-GPSLongitude"]
    )
    assert "GPSLatitude" in pre[0], pre

    popen_count = 0
    real_popen = subprocess.Popen

    def counting_popen(*args, **kwargs):
        nonlocal popen_count
        popen_count += 1
        return real_popen(*args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(client_mod.subprocess, "Popen", counting_popen)
        cfg = default_config()
        cfg["exiftool"]["write_workers"] = 3
        cfg["exiftool"]["read_workers"] = 2
        summary = strip_gps(tmp_path, cfg, client)

    assert summary.global_error == ""
    assert summary.failed_count == 0
    assert summary.processed_count == n_files
    assert summary.unprocessed_files == ()
    # Pool : quelques processus persistants seulement, pas un par fichier.
    assert popen_count < n_files // 2, f"Trop de processus lancés : {popen_count}"

    post = client.read_json_batch(
        paths[:5], extra_args=["-GPSLatitude", "-GPSLongitude"]
    )
    for obj in post:
        assert "GPSLatitude" not in obj and "GPSLongitude" not in obj
