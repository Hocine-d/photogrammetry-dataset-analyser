"""Tests du moteur d'analyse (``core/analysis_engine.py``)."""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from core import APP_VERSION, analysis_engine, read_mode
from core.analysis_engine import (
    AnalysisCallbacks,
    AnalysisEngine,
    build_cohorts,
    refine_with_subsec,
    supported_file_types,
)
from core.analysis_engine import (
    main as engine_cli_main,
)
from core.dataset_scanner import ScanResult
from core.exceptions import ConfigError
from core.immutable import deep_freeze
from core.models import (
    AnalysisStats,
    ExifToolRunStatus,
    Finding,
    GpsData,
    GpsState,
    Orientation,
    ReadResult,
    RuleContext,
    Scope,
    Severity,
)
from readers.exiftool_reader import ExifData, ExifReadResult
from readers.image_reader import PillowReadResult
from rules.base_rule import BaseRule
from tests.factories import make_photo, make_stats


def _read_check_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == "core.analysis_engine"
        and "Contrôle de lecture" in record.getMessage()
    ]


# ---------------------------------------------------------------------------
# Fonctions utilitaires pures
# ---------------------------------------------------------------------------


def test_supported_file_types_derives_from_scan_config(default_cfg: dict[str, Any]) -> None:
    default_types = supported_file_types(default_cfg)
    assert {
        "JPEG",
        "PNG",
        "TIFF",
        "BMP",
        "WEBP",
        "HEIC",
        "CR2",
        "CR3",
        "NEF",
        "ARW",
        "DNG",
    } <= default_types
    assert "PSD" not in default_types

    cfg = {
        "scan": {
            "pixel_extensions": [".JPG", ".png", ".inconnu"],
            "metadata_only_extensions": [".CR2", ".heif"],
        }
    }
    assert supported_file_types(cfg) == frozenset({"JPEG", "PNG", "CR2", "HEIC"})
    assert (
        supported_file_types(
            {"scan": {"pixel_extensions": [".xyz"], "metadata_only_extensions": [".abc"]}}
        )
        == frozenset()
    )


def test_exiftool_chunk_size_accepts_positive_int_and_defaults_to_50() -> None:
    assert analysis_engine._exiftool_chunk_size({"read_chunk_size": 7}) == 7
    assert analysis_engine._exiftool_chunk_size({}) == 50


@pytest.mark.parametrize("raw", [None, 0, -1, True, "50", 2.5])
def test_exiftool_chunk_size_falls_back_to_50(raw: object) -> None:
    assert analysis_engine._exiftool_chunk_size({"read_chunk_size": raw}) == 50


@pytest.mark.parametrize(
    ("exif_workers", "candidate_count", "chunk_size", "expected"),
    [
        (16, 1, 50, 1),
        (16, 50, 50, 1),
        (16, 51, 50, 2),
        (16, 100, 50, 2),
        (16, 300, 50, 6),
        (8, 300, 50, 6),
        (4, 300, 50, 4),
        (16, 10, 4, 3),
    ],
)
def test_exif_pool_worker_count_caps_on_useful_batches(
    exif_workers: int,
    candidate_count: int,
    chunk_size: int,
    expected: int,
) -> None:
    cfg = {"read_chunk_size": chunk_size}
    assert (
        analysis_engine._exif_pool_worker_count(exif_workers, candidate_count, cfg)
        == expected
    )


@pytest.mark.parametrize(
    ("subsec", "expected_us"),
    [
        (None, 0),
        ("", 0),
        ("abc", 0),
        ("5", 500_000),
        ("05", 50_000),
        ("123", 123_000),
        ("123456", 123_456),
        ("123456789", 123_456),
        ("a1b2c", 0),
        ("12x3", 0),
        (" 5", 0),
        ("٢٥", 0),  # chiffres non ASCII rejetés
    ],
)
def test_refine_with_subsec_variants(subsec: str | None, expected_us: int) -> None:
    base = datetime(2026, 3, 10, 12, 0, 0)
    refined = refine_with_subsec(base, subsec)
    assert refined.microsecond == expected_us
    assert refined.replace(microsecond=0) == base


def test_refine_with_subsec_rejects_mixed_string_and_preserves_microsecond() -> None:
    base = datetime(2026, 3, 10, 12, 0, 0, 123_456)
    assert refine_with_subsec(base, "12x3") == base
    assert refine_with_subsec(base, "a1b2c") == base


def test_refine_with_subsec_preserves_timezone() -> None:
    tz = timezone(timedelta(hours=2))
    base = datetime(2026, 3, 10, 23, 5, 13, tzinfo=tz)
    refined = refine_with_subsec(base, "5")
    assert refined.utcoffset() == timedelta(hours=2)
    assert refined.microsecond == 500_000


def test_build_cohorts_ignores_undated_and_separates_aware_from_naive() -> None:
    assert build_cohorts((make_photo("only_undated.jpg", datetime_original=None),)) == ()

    utc_plus_2 = timezone(timedelta(hours=2))
    photos = (
        make_photo("undated.jpg", datetime_original=None),
        make_photo("naive_2.jpg", datetime_original=datetime(2026, 3, 10, 10, 0, 5)),
        make_photo(
            "naive_1.jpg",
            datetime_original=datetime(2026, 3, 10, 10, 0, 0),
            subsec="5",
        ),
        make_photo(
            "aware_1.jpg",
            datetime_original=datetime(2026, 3, 10, 12, 0, 0, tzinfo=utc_plus_2),
        ),
        make_photo(
            "aware_2.jpg",
            datetime_original=datetime(2026, 3, 10, 10, 0, 10, tzinfo=UTC),
        ),
    )

    cohorts = build_cohorts(photos)
    assert [c.base for c in cohorts] == ["offset-aware", "naive"]

    aware, naive = cohorts
    assert [e.relative_path for e in aware.entries] == ["aware_1.jpg", "aware_2.jpg"]
    assert aware.deltas_s == pytest.approx((10.0,))

    assert [e.relative_path for e in naive.entries] == ["naive_1.jpg", "naive_2.jpg"]
    assert naive.entries[0].subsec == "5"
    assert naive.entries[0].refined.microsecond == 500_000
    assert naive.deltas_s == pytest.approx((4.5,))


# ---------------------------------------------------------------------------
# Pipeline complet
# ---------------------------------------------------------------------------


def test_run_full_pipeline_exif_orientation_duplicates_and_callbacks(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
) -> None:
    p1 = make_jpeg("img_a.jpg", size=(80, 40), color=(200, 10, 10))
    # Copie binaire stricte de img_a.jpg pour déclencher la passe 3 doublons.
    p2 = dataset_dir / "img_a_copy.jpg"
    p2.write_bytes(p1.read_bytes())
    make_jpeg("img_b.jpg", size=(60, 40), color=(10, 200, 10))
    (dataset_dir / "notes.txt").write_text("ignoré", encoding="utf-8")

    fake_exiftool_client.metadata_by_name = {
        "img_a.jpg": {
            "FileType": "JPEG",
            "ImageWidth": 80,
            "ImageHeight": 40,
            "Orientation": 6,  # permutation 80x40 -> 40x80 (Portrait)
            "Make": "Canon",
            "Model": "Canon EOS 5D",
            "FocalLength": 35.0,
            "DateTimeOriginal": "2026:03:10 14:00:00",
            "SubSecTimeOriginal": "25",
            "ExposureTime": 0.01,
            "ISO": 100,
            "Flash": 25,
        },
        "img_a_copy.jpg": {
            "FileType": "JPEG",
            "ImageWidth": 80,
            "ImageHeight": 40,
            "Orientation": 6,
            "Make": "Canon",
            "Model": "Canon EOS 5D",
            "FocalLength": 35.0,
            "DateTimeOriginal": "2026:03:10 14:00:00",
            "ExposureTime": 0.01,
            "ISO": 100,
            "Flash": 16,
        },
        "img_b.jpg": {
            "FileType": "JPEG",
            "ImageWidth": 60,
            "ImageHeight": 40,
            "Make": "Sony",
            "Model": "ILCE-7M4",
            "FocalLength": 50.0,
            "DateTimeOriginal": "2026:03:10 14:00:10",
            "ExposureTime": 0.02,
            "ISO": 200,
        },
    }

    stages: list[str] = []
    progress_events: list[tuple[int, int]] = []
    emitted_files: list[str] = []
    emitted_findings: list[str] = []
    errors: list[str] = []
    cancelled_called = False

    def _on_cancelled() -> None:
        nonlocal cancelled_called
        cancelled_called = True

    callbacks = AnalysisCallbacks(
        on_progress=lambda d, t: progress_events.append((d, t)),
        on_file=lambda rec: emitted_files.append(rec.relative_path),
        on_finding=lambda f: emitted_findings.append(f.rule_id),
        on_error=errors.append,
        on_stage=stages.append,
        on_cancelled=_on_cancelled,
    )

    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run(callbacks=callbacks)

    assert not report.is_partial
    assert not cancelled_called
    assert errors == []
    assert stages == [
        "Balayage du dossier…",
        "Calcul des empreintes d'intégrité…",
        "Lecture des métadonnées EXIF…",
        "Lecture des images…",
        "Détection des doublons…",
    ]
    assert progress_events
    assert progress_events[-1] == (4 * 3, 4 * 3)
    assert all(d <= t for d, t in progress_events)

    assert emitted_files == ["img_a.jpg", "img_a_copy.jpg", "img_b.jpg"]
    assert report.ignored_files == ("notes.txt",)
    assert report.default_dataset_name == dataset_dir.name
    assert report.generated_at.tzinfo is not None
    assert "preparation" not in report.analysis_config
    assert report.summary.total_files_detected == 4
    assert report.summary.images_supported == 3
    assert report.summary.non_image_files_ignored == 1
    assert report.summary.unreadable_files == 0

    by_path = {p.relative_path: p for p in report.photos}
    rec_a = by_path["img_a.jpg"]
    assert rec_a.read_result is ReadResult.OK
    assert (rec_a.width_raw, rec_a.height_raw) == (80, 40)
    assert (rec_a.width_effective, rec_a.height_effective) == (40, 80)
    assert rec_a.orientation is Orientation.PORTRAIT
    assert rec_a.flash_fired is True
    assert by_path["img_a_copy.jpg"].flash_fired is False
    assert by_path["img_b.jpg"].flash_fired is None
    assert rec_a.sha256_full is not None
    assert rec_a.sha256_full == by_path["img_a_copy.jpg"].sha256_full
    assert by_path["img_b.jpg"].sha256_full is None  # taille unique -> pas de SHA-256

    flash_findings = [f for f in report.findings if f.rule_id == "flash_fired"]
    assert len(flash_findings) == 1
    assert flash_findings[0].severity is Severity.INFORMATION
    assert flash_findings[0].scope is Scope.PHOTO
    assert flash_findings[0].affected_files == ("img_a.jpg",)

    rule_ids = {f.rule_id for f in report.findings}
    assert {
        "duplicate_exact",
        "multi_camera",
        "focal_variation",
        "mixed_equipment",
        "ignored_files",
    } <= rule_ids
    assert set(emitted_findings) == rule_ids


@pytest.mark.parametrize(
    ("file_count", "chunk_size", "read_workers", "expected_sessions"),
    [
        (5, 50, 8, 1),
        (4, 2, 8, 2),
        (5, 2, 8, 3),
        (5, 1, 2, 2),
    ],
)
def test_run_starts_only_useful_exif_processes(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
    file_count: int,
    chunk_size: int,
    read_workers: int,
    expected_sessions: int,
) -> None:
    for index in range(file_count):
        make_jpeg(f"img_{index:02d}.jpg", size=(24, 16))
    default_cfg["analysis"]["detect_exact_duplicates"] = False
    default_cfg["exiftool"]["read_transport"] = "stay_open"
    default_cfg["exiftool"]["read_chunk_size"] = chunk_size
    default_cfg["exiftool"]["read_workers"] = read_workers

    created_workers: list[int] = []
    warm_up_calls: list[int] = []
    real_from_client = analysis_engine.ExifToolReadPool.from_client
    real_warm_up = analysis_engine.ExifToolReadPool.warm_up

    def spy_from_client(
        _cls: type[analysis_engine.ExifToolReadPool],
        client: Any,
        max_workers: int,
        **kwargs: Any,
    ) -> analysis_engine.ExifToolReadPool:
        created_workers.append(max_workers)
        return real_from_client(client, max_workers, **kwargs)

    def spy_warm_up(self: analysis_engine.ExifToolReadPool) -> list[Any]:
        warm_up_calls.append(self.max_workers)
        return real_warm_up(self)

    monkeypatch.setattr(
        analysis_engine.ExifToolReadPool,
        "from_client",
        classmethod(spy_from_client),
    )
    monkeypatch.setattr(analysis_engine.ExifToolReadPool, "warm_up", spy_warm_up)

    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run()

    assert not report.is_partial
    assert len(report.photos) == file_count
    assert created_workers == [expected_sessions]
    assert warm_up_calls == [expected_sessions]
    assert 1 <= len(fake_exiftool_client.stay_open_sessions) <= expected_sessions


def test_run_copies_all_exif_fields_orientations_and_date_stats(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("a_portrait_exif6.jpg", size=(40, 80), color=(10, 20, 30))
    make_jpeg("b_square.jpg", size=(50, 50), color=(40, 50, 60))
    make_jpeg("c_no_exif.jpg", size=(60, 40), color=(70, 80, 90))

    dt_a = datetime(2026, 3, 10, 23, 5, 13)
    exif_map = {
        "a_portrait_exif6.jpg": ExifData(
            relative_path="a_portrait_exif6.jpg",
            file_type="JPEG",
            make="Canon",
            model="EOS R5",
            lens_model="RF 24-70",
            focal_length_mm=35.0,
            focal_length_35mm=35.0,
            aperture_f=2.8,
            iso=400,
            exposure_time_s=0.01,
            datetime_original=dt_a,
            subsec="25",
            orientation_tag=6,  # 40x80 -> 80x40 (Paysage)
            white_balance="Auto",
            flash_fired=True,
            gps=GpsData(48.0, 2.0, 35.0),
            gps_state=GpsState.OK,
            warnings=("w1",),
        ),
        "b_square.jpg": ExifData(
            relative_path="b_square.jpg",
            file_type="JPEG",
            exposure_time_s=0.03,
            datetime_parse_failed=True,
            flash_fired=False,
        ),
    }

    def fake_read_exif(
        source, paths, client, cancel_check=None, on_batch_done=None, **_kwargs
    ):
        if on_batch_done is not None:
            on_batch_done(len(paths), len(paths))
        return ExifReadResult(data=exif_map, status=ExifToolRunStatus(available=True))

    recorded_stats: list[AnalysisStats] = []

    class _StatsSpyRule(BaseRule):
        rule_id = "stats_spy"
        scope = Scope.DATASET
        severity = Severity.INFORMATION

        def evaluate(self, context: RuleContext):
            recorded_stats.append(context.stats)
            return ()

    monkeypatch.setattr(analysis_engine, "read_exif_metadata", fake_read_exif)
    monkeypatch.setattr(analysis_engine, "PHOTO_RULES", ())
    monkeypatch.setattr(analysis_engine, "DATASET_RULES", (_StatsSpyRule(),))

    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run()
    by_path = {p.relative_path: p for p in report.photos}

    rec_a = by_path["a_portrait_exif6.jpg"]
    assert rec_a.read_result is ReadResult.OK
    assert rec_a.format == "JPEG"
    assert (rec_a.width_raw, rec_a.height_raw) == (40, 80)
    assert (rec_a.width_effective, rec_a.height_effective) == (80, 40)
    assert rec_a.orientation is Orientation.LANDSCAPE
    assert rec_a.filename == "a_portrait_exif6.jpg"
    assert rec_a.extension == ".jpg"
    assert rec_a.size_bytes > 0
    assert rec_a.mtime_ns > 0
    assert rec_a.mtime == pytest.approx(rec_a.mtime_ns / 1_000_000_000)
    assert rec_a.integrity_fingerprint is not None
    assert rec_a.camera_make == "Canon"
    assert rec_a.camera_model == "EOS R5"
    assert rec_a.lens_model == "RF 24-70"
    assert rec_a.focal_length_mm == 35.0
    assert rec_a.focal_length_35mm == 35.0
    assert rec_a.aperture_f == 2.8
    assert rec_a.iso == 400
    assert rec_a.exposure_time_s == 0.01
    assert rec_a.datetime_original == dt_a
    assert rec_a.subsec == "25"
    assert rec_a.orientation_tag == 6
    assert rec_a.white_balance == "Auto"
    assert rec_a.flash_fired is True
    assert rec_a.gps is not None
    assert (rec_a.gps.latitude, rec_a.gps.longitude, rec_a.gps.altitude_m) == (48.0, 2.0, 35.0)
    assert rec_a.gps_state is GpsState.OK
    assert rec_a.exif_warnings == ("w1",)

    assert by_path["b_square.jpg"].orientation is Orientation.SQUARE_OR_OTHER
    assert by_path["b_square.jpg"].datetime_original is None
    assert by_path["b_square.jpg"].flash_fired is False

    # Aucune donnée EXIF inventée (None plutôt que 0 ou "").
    rec_c = by_path["c_no_exif.jpg"]
    assert rec_c.orientation is Orientation.LANDSCAPE
    assert rec_c.camera_make is None
    assert rec_c.camera_model is None
    assert rec_c.lens_model is None
    assert rec_c.focal_length_mm is None
    assert rec_c.iso is None
    assert rec_c.exposure_time_s is None
    assert rec_c.datetime_original is None
    assert rec_c.flash_fired is None
    assert rec_c.gps is None
    assert rec_c.gps_state is GpsState.ABSENT

    assert len(recorded_stats) == 1
    stats = recorded_stats[0]
    assert stats.dates_unparseable_count == 1
    assert stats.dates_missing_count == 1
    assert stats.exposure_time_sample_count == 2
    assert stats.exposure_time_median_s == pytest.approx(0.02)


def test_run_without_duplicate_detection_skips_duplicate_stage_and_full_hash(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default_cfg["analysis"]["detect_exact_duplicates"] = False
    p1 = make_jpeg("one.jpg", size=(50, 50))
    (dataset_dir / "two.jpg").write_bytes(p1.read_bytes())

    monkeypatch.setattr(
        analysis_engine,
        "scan_duplicates",
        lambda *args, **kwargs: pytest.fail("scan_duplicates ne doit pas être appelé"),
    )

    stages: list[str] = []
    progress_events: list[tuple[int, int]] = []
    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run(
        callbacks=AnalysisCallbacks(
            on_progress=lambda d, t: progress_events.append((d, t)),
            on_stage=stages.append,
        )
    )

    assert "Détection des doublons…" not in stages
    assert progress_events[-1] == (3 * 2, 3 * 2)
    assert all(p.sha256_full is None for p in report.photos)
    assert all(f.rule_id != "duplicate_exact" for f in report.findings)


def test_run_with_compute_full_sha256_computes_hashes_even_without_duplicates(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
) -> None:
    default_cfg["analysis"]["detect_exact_duplicates"] = False
    default_cfg["preparation"]["compute_full_sha256"] = True
    make_jpeg("a.jpg", size=(40, 30), color=(1, 2, 3))
    make_jpeg("b.jpg", size=(70, 30), color=(4, 5, 6))

    stages: list[str] = []
    progress_events: list[tuple[int, int]] = []
    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run(
        callbacks=AnalysisCallbacks(
            on_progress=lambda d, t: progress_events.append((d, t)),
            on_stage=stages.append,
        )
    )

    assert "Calcul des empreintes SHA-256 complètes…" in stages
    # 3 étapes de base + 1 étape SHA-256 complet = 4 * 2 unités
    assert progress_events[-1] == (4 * 2, 4 * 2)
    assert all(p.sha256_full and len(p.sha256_full) == 64 for p in report.photos)


def test_run_with_duplicates_and_compute_full_sha256_completes_missing_hashes(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
) -> None:
    default_cfg["analysis"]["detect_exact_duplicates"] = True
    default_cfg["preparation"]["compute_full_sha256"] = True

    p1 = make_jpeg("dup_a.jpg", size=(40, 30), color=(10, 20, 30))
    (dataset_dir / "dup_b.jpg").write_bytes(p1.read_bytes())
    make_jpeg("unique.jpg", size=(70, 30), color=(40, 50, 60))

    stages: list[str] = []
    progress_events: list[tuple[int, int]] = []
    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run(
        callbacks=AnalysisCallbacks(
            on_progress=lambda d, t: progress_events.append((d, t)),
            on_stage=stages.append,
        )
    )

    assert "Détection des doublons…" in stages
    assert "Calcul des empreintes SHA-256 complètes…" in stages
    # 4 étapes avec doublons + 1 étape SHA-256 complet = 5 * 3 unités
    assert progress_events[-1] == (5 * 3, 5 * 3)
    by_path = {p.relative_path: p for p in report.photos}
    assert by_path["dup_a.jpg"].sha256_full == by_path["dup_b.jpg"].sha256_full
    assert by_path["unique.jpg"].sha256_full and len(by_path["unique.jpg"].sha256_full) == 64


def test_run_classifies_metadata_only_unsupported_and_unreadable(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_corrupt_file,
    fake_exiftool_client,
) -> None:
    # .cr2 est en metadata_only_extensions ; .jpg avec contenu illisible et FileType PDF -> UNSUPPORTED.
    (dataset_dir / "raw_ok.cr2").write_bytes(b"RAW-PLACEHOLDER")
    (dataset_dir / "raw_no_dims.cr2").write_bytes(b"RAW-NO-DIMS")
    make_corrupt_file("weird.jpg", content=b"%PDF-1.4")
    make_corrupt_file("broken.jpg", content=b"garbage-bytes")

    fake_exiftool_client.metadata_by_name = {
        "raw_ok.cr2": {"FileType": "cr2", "ImageWidth": 4000, "ImageHeight": 3000},
        "raw_no_dims.cr2": {"FileType": "Cr2", "ImageWidth": 0, "ImageHeight": 3000},
        "weird.jpg": {"FileType": "Pdf", "ImageWidth": 800, "ImageHeight": 600},
        "broken.jpg": {},
    }

    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run()
    by_path = {p.relative_path: p for p in report.photos}

    assert by_path["raw_ok.cr2"].read_result is ReadResult.METADATA_ONLY
    assert by_path["raw_ok.cr2"].read_error == "pixels non décodables par Pillow"
    assert by_path["raw_ok.cr2"].format == "CR2"
    assert (
        by_path["raw_ok.cr2"].width_effective,
        by_path["raw_ok.cr2"].height_effective,
    ) == (4000, 3000)

    assert by_path["raw_no_dims.cr2"].read_result is ReadResult.UNREADABLE
    assert by_path["weird.jpg"].read_result is ReadResult.UNSUPPORTED
    assert by_path["weird.jpg"].format == "PDF"
    assert "format PDF non exploitable par l'application" in (
        by_path["weird.jpg"].read_error or ""
    )
    assert by_path["broken.jpg"].read_result is ReadResult.UNREADABLE
    assert report.summary.unreadable_files == 2

    rule_ids = {f.rule_id for f in report.findings}
    assert "metadata_only_files" in rule_ids
    assert "unreadable_file" in rule_ids


def test_classify_read_uppercases_exif_file_type_fallback(
    dataset_dir: Path, default_cfg: dict[str, Any]
) -> None:
    engine = AnalysisEngine(default_cfg, dataset_dir)
    exif = ExifData(relative_path="raw.cr2", file_type="cr2", width=4000, height=3000)
    read_result, _error, fmt, width, height = engine._classify_read("raw.cr2", exif, None)
    assert read_result is ReadResult.METADATA_ONLY
    assert fmt == "CR2"
    assert (width, height) == (4000, 3000)


def test_run_isolates_file_disappearing_after_scan(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    p_ok = make_jpeg("a.jpg", size=(40, 30))
    missing = dataset_dir / "missing.jpg"  # absent sur disque -> stat() échoue
    default_cfg["analysis"]["detect_exact_duplicates"] = False

    monkeypatch.setattr(
        analysis_engine,
        "scan_dataset",
        lambda src, _cfg: ScanResult(
            source=src,
            candidates=(p_ok, missing),
            ignored_files=(),
            subdirectories=(),
        ),
    )

    errors: list[str] = []
    progress: list[tuple[int, int]] = []
    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run(
        callbacks=AnalysisCallbacks(
            on_error=errors.append,
            on_progress=lambda d, t: progress.append((d, t)),
        )
    )

    by_path = {p.relative_path: p for p in report.photos}
    assert len(errors) == 1
    assert "missing.jpg : accès impossible" in errors[0]
    assert by_path["missing.jpg"].read_result is ReadResult.UNREADABLE
    assert by_path["missing.jpg"].size_bytes == 0
    assert by_path["missing.jpg"].mtime_ns == 0
    assert by_path["missing.jpg"].integrity_fingerprint is None
    assert "accès impossible" in (by_path["missing.jpg"].read_error or "")
    assert by_path["a.jpg"].read_result is ReadResult.OK
    assert report.summary.total_volume_bytes == p_ok.stat().st_size
    assert report.summary.unreadable_files == 1
    assert progress[-1] == (3 * 2, 3 * 2)


def test_run_respects_image_read_config_and_isolates_decoder_exceptions(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    make_jpeg("ok.jpg", size=(40, 30))
    make_jpeg("crash.jpg", size=(40, 30))

    default_cfg["analysis"]["detect_exact_duplicates"] = False
    default_cfg["analysis"]["max_workers"] = 1
    default_cfg["analysis"]["read_check_mode"] = "header"
    default_cfg["analysis"]["max_decode_memory_mb"] = 5
    default_cfg["analysis"]["max_image_pixels"] = 123_456

    configured_limits: list[int | None] = []
    seen_calls: list[tuple[str, str, int]] = []

    def fake_configure_limits(max_pixels: int | None) -> None:
        configured_limits.append(max_pixels)

    def fake_read_image(path: Path, mode: str = "full", budget: Any = None):
        seen_calls.append((path.name, mode, budget.max_bytes))
        if path.name == "crash.jpg":
            raise RuntimeError("décodage cassé")
        return PillowReadResult(
            format="JPEG", width=40, height=30, decoded=True, error=None, bomb_warning=False
        )

    monkeypatch.setattr(analysis_engine, "configure_pillow_limits", fake_configure_limits)
    monkeypatch.setattr(analysis_engine, "read_image", fake_read_image)

    errors: list[str] = []
    with caplog.at_level(logging.INFO, logger="core.analysis_engine"):
        report = AnalysisEngine(
            default_cfg, dataset_dir, client=fake_exiftool_client
        ).run(callbacks=AnalysisCallbacks(on_error=errors.append))

    by_path = {p.relative_path: p for p in report.photos}
    assert configured_limits == [123_456]
    assert sorted(seen_calls) == [
        ("crash.jpg", "header", 5 * 1024 * 1024),
        ("ok.jpg", "header", 5 * 1024 * 1024),
    ]
    assert by_path["ok.jpg"].read_result is ReadResult.OK
    assert by_path["crash.jpg"].read_result is ReadResult.UNREADABLE
    assert len(errors) == 1
    assert "crash.jpg : lecture d'image en échec" in errors[0]
    assert report.read_check is not None
    assert report.read_check.effective == "header"
    assert report.read_check.reason == "explicit"
    records = _read_check_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert "header → header" in records[0].getMessage()
    assert "reason=explicit" in records[0].getMessage()


def test_run_with_unavailable_exiftool_keeps_pixels_and_flags_incomplete_exif(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
) -> None:
    make_jpeg("pixel.jpg", size=(64, 48))
    fake_exiftool_client.available = False

    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run()

    assert len(report.photos) == 1
    assert report.photos[0].read_result is ReadResult.OK
    assert report.photos[0].format == "JPEG"
    assert (report.photos[0].width_effective, report.photos[0].height_effective) == (64, 48)
    assert any(
        f.rule_id == "exif_analysis_incomplete" and f.severity is Severity.AVERTISSEMENT
        for f in report.findings
    )


def test_run_empty_dataset_with_ignored_files(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    fake_exiftool_client,
) -> None:
    (dataset_dir / "readme.txt").write_text("pas une image", encoding="utf-8")

    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run()

    assert not report.is_partial
    assert report.photos == ()
    assert report.ignored_files == ("readme.txt",)
    assert report.summary.images_supported == 0
    assert report.summary.total_files_detected == 1
    assert [f.rule_id for f in report.findings] == ["ignored_files"]
    assert report.read_check is not None
    assert report.read_check.pixel_file_count == 0
    assert report.read_check.effective == "full"
    assert report.read_check.reason == "auto_cost_below_budget"


def test_run_empty_dataset_with_explicit_header_logs_info_not_warning(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    fake_exiftool_client,
    caplog: pytest.LogCaptureFixture,
) -> None:
    (dataset_dir / "readme.txt").write_text("pas une image", encoding="utf-8")
    default_cfg["analysis"]["read_check_mode"] = "header"

    with caplog.at_level(logging.INFO, logger="core.analysis_engine"):
        report = AnalysisEngine(
            default_cfg, dataset_dir, client=fake_exiftool_client
        ).run()

    assert report.read_check is not None
    assert report.read_check.configured == "header"
    assert report.read_check.effective == "header"
    assert report.read_check.reason == "explicit"
    assert report.read_check.pixel_file_count == 0
    records = _read_check_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert "aucun fichier pixel à contrôler" in records[0].getMessage()
    assert not any(r.levelno >= logging.WARNING for r in records)


def _fake_ok_read_image(modes: list[str]) -> Any:
    def _reader(path: Path, mode: str = "full", budget: Any = None) -> PillowReadResult:
        modes.append(mode)
        return PillowReadResult(
            format="JPEG", width=40, height=30, decoded=True, error=None, bomb_warning=False
        )

    return _reader


def test_run_auto_small_dataset_stays_full_and_never_passes_auto_to_read_image(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    make_jpeg("a.jpg", size=(40, 30))
    default_cfg["analysis"]["detect_exact_duplicates"] = False
    default_cfg["analysis"]["max_workers"] = 8
    fake_exiftool_client.metadata_by_name["a.jpg"] = {
        "FileType": "JPEG",
        "ImageWidth": 4000,
        "ImageHeight": 3000,
    }
    modes: list[str] = []
    monkeypatch.setattr(analysis_engine, "read_image", _fake_ok_read_image(modes))

    with caplog.at_level(logging.INFO, logger="core.analysis_engine"):
        report = AnalysisEngine(
            default_cfg, dataset_dir, client=fake_exiftool_client
        ).run()

    assert default_cfg["analysis"]["read_check_mode"] == "auto"
    assert report.analysis_config["analysis"]["read_check_mode"] == "auto"
    assert report.read_check is not None
    assert report.read_check.configured == "auto"
    assert report.read_check.effective == "full"
    assert report.read_check.reason == "auto_cost_below_budget"
    assert report.read_check.pixel_file_count == 1
    assert report.read_check.unknown_dimensions_count == 0
    assert modes == ["full"]
    records = _read_check_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    message = records[0].getMessage()
    assert "auto → full" in message
    assert "reason=auto_cost_below_budget" in message
    assert "workers=8" in message
    assert "cpu=" in message


def test_run_auto_costly_dataset_switches_to_header_with_single_warning(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    make_jpeg("big.jpg", size=(40, 30))
    default_cfg["analysis"]["detect_exact_duplicates"] = False
    default_cfg["analysis"]["max_workers"] = 8
    monkeypatch.setattr(analysis_engine.os, "cpu_count", lambda: 8)
    fake_exiftool_client.metadata_by_name["big.jpg"] = {
        "FileType": "JPEG",
        "ImageWidth": 6000,
        "ImageHeight": 4000,
    }
    monkeypatch.setattr(read_mode, "AUTO_FULL_BUDGET_SECONDS", 0.01)
    modes: list[str] = []
    monkeypatch.setattr(analysis_engine, "read_image", _fake_ok_read_image(modes))

    with caplog.at_level(logging.INFO, logger="core.analysis_engine"):
        report = AnalysisEngine(
            default_cfg, dataset_dir, client=fake_exiftool_client
        ).run()

    size_bytes = (dataset_dir / "big.jpg").stat().st_size
    expected_estimate = size_bytes / (400 * 1024 * 1024) + (24.0 / 4.0) / 10.0 / 8
    assert report.read_check is not None
    assert report.read_check.configured == "auto"
    assert report.read_check.effective == "header"
    assert report.read_check.reason == "auto_cost_above_budget"
    assert report.read_check.unknown_dimensions_count == 0
    assert report.read_check.estimated_full_seconds == pytest.approx(expected_estimate)
    assert report.read_check.budget_seconds == 0.01
    assert modes == ["header"]
    records = _read_check_records(caplog)
    assert len(records) == 1
    message = records[0].getMessage()
    assert records[0].levelno == logging.WARNING
    assert "auto → header" in message
    assert "reason=auto_cost_above_budget" in message
    assert "peut être classé OK" in message
    assert "workers=8" in message
    assert "cpu=8" in message


def test_run_explicit_full_stays_full_on_costly_dataset(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    make_jpeg("big.jpg", size=(40, 30))
    default_cfg["analysis"]["detect_exact_duplicates"] = False
    default_cfg["analysis"]["max_workers"] = 8
    default_cfg["analysis"]["read_check_mode"] = "full"
    fake_exiftool_client.metadata_by_name["big.jpg"] = {
        "FileType": "JPEG",
        "ImageWidth": 6000,
        "ImageHeight": 4000,
    }
    monkeypatch.setattr(read_mode, "AUTO_FULL_BUDGET_SECONDS", 0.001)
    modes: list[str] = []
    monkeypatch.setattr(analysis_engine, "read_image", _fake_ok_read_image(modes))

    with caplog.at_level(logging.INFO, logger="core.analysis_engine"):
        report = AnalysisEngine(
            default_cfg, dataset_dir, client=fake_exiftool_client
        ).run()

    assert report.read_check is not None
    assert report.read_check.configured == "full"
    assert report.read_check.effective == "full"
    assert report.read_check.reason == "explicit"
    assert report.read_check.estimated_full_seconds > report.read_check.budget_seconds
    assert modes == ["full"]
    records = _read_check_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert "full → full" in records[0].getMessage()


def test_run_auto_with_unavailable_exiftool_counts_unknown_dimensions_and_is_conservative(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("a.jpg", size=(40, 30))
    make_jpeg("b.jpg", size=(40, 30))
    default_cfg["analysis"]["detect_exact_duplicates"] = False
    default_cfg["analysis"]["max_workers"] = 8
    monkeypatch.setattr(analysis_engine.os, "cpu_count", lambda: 8)
    fake_exiftool_client.available = False
    modes: list[str] = []
    monkeypatch.setattr(analysis_engine, "read_image", _fake_ok_read_image(modes))

    engine = AnalysisEngine(default_cfg, dataset_dir, client=fake_exiftool_client)
    report = engine.run()

    assert report.read_check is not None
    assert report.read_check.pixel_file_count == 2
    assert report.read_check.unknown_dimensions_count == 2
    assert report.read_check.effective == "full"
    assert modes == ["full", "full"]
    assert "auto" not in modes

    # Coût forfaitaire 12 Mpx par fichier (JPEG draft, 8 slots) : 0,075 s + I/O.
    modes.clear()
    monkeypatch.setattr(read_mode, "AUTO_FULL_BUDGET_SECONDS", 0.05)
    report_header = engine.run()
    assert report_header.read_check is not None
    assert report_header.read_check.effective == "header"
    assert report_header.read_check.reason == "auto_cost_above_budget"
    assert report_header.read_check.unknown_dimensions_count == 2
    assert modes == ["header", "header"]


def test_run_passes_os_cpu_count_to_cap_auto_estimation(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("a.jpg", size=(40, 30))
    default_cfg["analysis"]["detect_exact_duplicates"] = False
    default_cfg["analysis"]["max_workers"] = 8
    monkeypatch.setattr(analysis_engine.os, "cpu_count", lambda: 2)
    fake_exiftool_client.metadata_by_name["a.jpg"] = {
        "FileType": "JPEG",
        "ImageWidth": 4000,
        "ImageHeight": 3000,
    }
    modes: list[str] = []
    monkeypatch.setattr(analysis_engine, "read_image", _fake_ok_read_image(modes))

    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run()

    size_bytes = (dataset_dir / "a.jpg").stat().st_size
    expected = size_bytes / (400 * 1024 * 1024) + (12.0 / 4.0) / 10.0 / 2
    assert report.read_check is not None
    assert report.read_check.unknown_dimensions_count == 0
    assert report.read_check.estimated_full_seconds == pytest.approx(expected)


# ---------------------------------------------------------------------------
# Annulation coopérative et réutilisation
# ---------------------------------------------------------------------------


def test_run_cancelled_before_start_returns_partial_without_rules(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("a.jpg")
    monkeypatch.setattr(
        analysis_engine,
        "read_exif_metadata",
        lambda *args, **kwargs: pytest.fail("read_exif_metadata ne doit pas être appelé"),
    )

    cancelled_events: list[bool] = []
    finding_events: list[Any] = []

    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run(
        callbacks=AnalysisCallbacks(
            on_finding=finding_events.append,
            on_cancelled=lambda: cancelled_events.append(True),
        ),
        cancel_check=lambda: True,
    )

    assert report.is_partial is True
    assert report.photos == ()
    assert report.findings == ()
    assert report.summary.images_supported == 1
    assert report.summary.total_files_detected == 1
    assert finding_events == []
    assert cancelled_events == [True]


def test_run_cancelled_mid_pipeline_skips_rules(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
) -> None:
    make_jpeg("a.jpg")
    make_jpeg("b.jpg")
    checks = 0

    def _cancel_after_identities() -> bool:
        nonlocal checks
        checks += 1
        # Annule après la collecte d'identités / pendant EXIF.
        return checks >= 3

    cancelled_events: list[bool] = []
    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run(
        callbacks=AnalysisCallbacks(on_cancelled=lambda: cancelled_events.append(True)),
        cancel_check=_cancel_after_identities,
    )

    assert report.is_partial is True
    assert report.findings == ()
    assert cancelled_events == [True]


def test_run_cancelled_during_exif_still_records_read_check_with_info_only(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    make_jpeg("a.jpg")
    default_cfg["analysis"]["detect_exact_duplicates"] = False
    # Un coût forfaitaire (repli 12 Mpx) dépassant le budget abaissé : la
    # décision vaudrait "header", mais Pillow ne doit pas tourner après annulation.
    monkeypatch.setattr(read_mode, "AUTO_FULL_BUDGET_SECONDS", 0.001)
    called: list[str] = []
    monkeypatch.setattr(
        analysis_engine,
        "read_image",
        lambda path, mode="full", budget=None: called.append(mode),
    )
    exif_entered = threading.Event()
    engine = AnalysisEngine(default_cfg, dataset_dir, client=fake_exiftool_client)
    real_read_exif = engine._read_exif

    def _read_exif_then_arm_cancel(*args, **kwargs):
        exif_entered.set()
        return real_read_exif(*args, **kwargs)

    monkeypatch.setattr(engine, "_read_exif", _read_exif_then_arm_cancel)

    with caplog.at_level(logging.INFO, logger="core.analysis_engine"):
        report = engine.run(cancel_check=exif_entered.is_set)

    assert report.is_partial is True
    assert report.read_check is not None
    assert report.read_check.effective == "header"
    assert report.read_check.reason == "auto_cost_above_budget"
    assert report.read_check.unknown_dimensions_count == 1
    assert called == []
    records = _read_check_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    message = records[0].getMessage()
    assert "lecture Pillow non exécutée (analyse annulée)" in message
    assert not any(r.levelno >= logging.WARNING for r in records)


def test_run_stops_submitting_pillow_tasks_after_cancellation(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("a.jpg", "b.jpg", "c.jpg", "d.jpg"):
        make_jpeg(name)

    default_cfg["analysis"]["max_workers"] = 1  # fenêtre bornée à max(2, 2*1) = 2 tâches
    stop_event = threading.Event()
    started: list[str] = []

    def fake_read_image(path: Path, mode: str = "full", budget: Any = None):
        started.append(path.name)
        stop_event.set()
        return PillowReadResult(
            format="JPEG", width=40, height=30, decoded=True, error=None, bomb_warning=False
        )

    monkeypatch.setattr(analysis_engine, "read_image", fake_read_image)

    cancelled_events: list[bool] = []
    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run(
        callbacks=AnalysisCallbacks(on_cancelled=lambda: cancelled_events.append(True)),
        cancel_check=stop_event.is_set,
    )

    assert report.is_partial is True
    assert report.findings == ()
    assert cancelled_events == [True]
    assert 1 <= len(started) <= 2
    assert "c.jpg" not in started and "d.jpg" not in started
    assert report.read_check is not None
    assert report.read_check.effective in ("full", "header")


def test_write_json_atomic_fsyncs_parent_directory_after_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, Path]] = []
    real_replace = analysis_engine.os.replace

    def spy_replace(src: Any, dst: Any) -> None:
        events.append(("replace", Path(dst)))
        real_replace(src, dst)

    def spy_fsync(path: Path) -> None:
        events.append(("fsync", Path(path)))

    monkeypatch.setattr(analysis_engine.os, "replace", spy_replace)
    monkeypatch.setattr(analysis_engine, "fsync_directory", spy_fsync, raising=False)
    target = tmp_path / "report.json"
    analysis_engine._write_json_atomic(target, {"ok": True})
    assert events == [("replace", target), ("fsync", tmp_path)]
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}


def test_collect_identities_uses_extended_path_for_initial_stat(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("a.jpg")
    default_cfg["analysis"]["detect_exact_duplicates"] = False
    calls: list[Path] = []

    def spy_extended(path: Path) -> Path:
        calls.append(path)
        return path

    monkeypatch.setattr(
        analysis_engine, "extended_path", spy_extended, raising=False
    )
    AnalysisEngine(default_cfg, dataset_dir, client=fake_exiftool_client).run()

    assert [path.name for path in calls] == ["a.jpg"]


def test_collect_identities_binds_partial_fingerprint_to_initial_stat(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("a.jpg")
    default_cfg["analysis"]["detect_exact_duplicates"] = False
    real_fingerprint = analysis_engine.compute_integrity_fingerprint
    seen: dict[str, tuple[int, int] | None] = {}

    def spy_fingerprint(path: Path, expected_identity: tuple[int, int] | None = None):
        seen[path.name] = expected_identity
        return real_fingerprint(path)

    monkeypatch.setattr(
        analysis_engine, "compute_integrity_fingerprint", spy_fingerprint
    )
    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run()

    assert seen["a.jpg"] == (
        report.photos[0].size_bytes,
        report.photos[0].mtime_ns,
    )


def test_partial_mode_never_calls_full_sha256(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("a.jpg")
    default_cfg["analysis"]["detect_exact_duplicates"] = False
    default_cfg["preparation"]["integrity_mode"] = "partial"
    default_cfg["preparation"]["compute_full_sha256"] = False
    monkeypatch.setattr(
        analysis_engine,
        "compute_sha256_full",
        lambda _path: pytest.fail("Aucun SHA-256 complet attendu en mode partial"),
    )

    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run()

    assert report.photos[0].integrity_fingerprint is not None
    assert report.photos[0].sha256_full is None


def test_full_enrichment_rejects_digest_if_file_changes_during_single_read(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("a.jpg")
    default_cfg["analysis"]["detect_exact_duplicates"] = False
    default_cfg["analysis"]["max_workers"] = 1
    default_cfg["preparation"]["compute_full_sha256"] = True
    calls: list[str] = []

    def fake_sha256(path: Path) -> str:
        calls.append(path.name)
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        return "0" * 64

    monkeypatch.setattr(analysis_engine, "compute_sha256_full", fake_sha256)
    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run()

    assert calls == ["a.jpg"]
    assert report.photos[0].sha256_full is None


def test_run_cancelled_during_duplicates_skips_full_sha256_and_rules(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("a.jpg")
    default_cfg["preparation"]["compute_full_sha256"] = True
    stop_event = threading.Event()

    real_scan_duplicates = analysis_engine.scan_duplicates
    verify_calls: list[bool] = []

    def fake_scan_duplicates(
        identities,
        detect,
        cancel_check=None,
        on_progress=None,
        verify_identity=False,
        max_workers=None,
    ):
        verify_calls.append(verify_identity)
        result = real_scan_duplicates(
            identities,
            detect,
            cancel_check=cancel_check,
            on_progress=on_progress,
            verify_identity=verify_identity,
            max_workers=max_workers,
        )
        stop_event.set()
        return result

    monkeypatch.setattr(analysis_engine, "scan_duplicates", fake_scan_duplicates)
    monkeypatch.setattr(
        analysis_engine,
        "compute_sha256_full",
        lambda path: pytest.fail("SHA-256 complet ne doit pas tourner après annulation"),
    )

    cancelled_events: list[bool] = []
    findings_seen: list[Any] = []
    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run(
        callbacks=AnalysisCallbacks(
            on_finding=findings_seen.append,
            on_cancelled=lambda: cancelled_events.append(True),
        ),
        cancel_check=stop_event.is_set,
    )

    assert report.is_partial is True
    assert [p.relative_path for p in report.photos] == ["a.jpg"]
    assert report.photos[0].sha256_full is None
    assert report.findings == ()
    assert findings_seen == []
    assert cancelled_events == [True]
    assert verify_calls == [True]


def test_run_cancelled_during_full_sha256_enrichment_stops_and_skips_rules(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("a.jpg", "b.jpg", "c.jpg", "d.jpg"):
        make_jpeg(name)

    default_cfg["analysis"]["detect_exact_duplicates"] = False
    default_cfg["analysis"]["max_workers"] = 1
    default_cfg["preparation"]["compute_full_sha256"] = True

    stop_event = threading.Event()
    hashed: list[str] = []

    def fake_sha(path: Path) -> str:
        hashed.append(path.name)
        stop_event.set()
        return "0" * 64

    monkeypatch.setattr(analysis_engine, "compute_sha256_full", fake_sha)

    cancelled_events: list[bool] = []
    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run(
        callbacks=AnalysisCallbacks(on_cancelled=lambda: cancelled_events.append(True)),
        cancel_check=stop_event.is_set,
    )

    assert report.is_partial is True
    assert report.findings == ()
    assert cancelled_events == [True]
    assert 1 <= len(hashed) <= 2
    assert "c.jpg" not in hashed and "d.jpg" not in hashed


def test_cancel_after_build_records_marks_partial_and_skips_post_steps(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("a.jpg")
    stop_event = threading.Event()
    engine = AnalysisEngine(default_cfg, dataset_dir, client=fake_exiftool_client)
    real_build_records = engine._build_records

    def build_then_cancel(*args, **kwargs):
        result = real_build_records(*args, **kwargs)
        stop_event.set()
        return result

    monkeypatch.setattr(engine, "_build_records", build_then_cancel)
    monkeypatch.setattr(
        engine,
        "_run_rules",
        lambda *_a, **_k: pytest.fail("règles exécutées après annulation"),
    )
    emitted: list[str] = []
    findings: list[Any] = []
    cancelled: list[bool] = []

    report = engine.run(
        callbacks=AnalysisCallbacks(
            on_file=lambda rec: emitted.append(rec.relative_path),
            on_finding=findings.append,
            on_cancelled=lambda: cancelled.append(True),
        ),
        cancel_check=stop_event.is_set,
    )

    assert report.is_partial is True
    assert report.findings == ()
    assert findings == []
    assert emitted == []
    assert cancelled == [True]


def test_cancel_during_on_file_stops_emissions_and_rules(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("a.jpg")
    make_jpeg("b.jpg")
    stop_event = threading.Event()
    engine = AnalysisEngine(default_cfg, dataset_dir, client=fake_exiftool_client)
    monkeypatch.setattr(
        engine,
        "_run_rules",
        lambda *_a, **_k: pytest.fail("règles exécutées après annulation"),
    )
    emitted: list[str] = []
    cancelled: list[bool] = []

    def on_file(record) -> None:
        emitted.append(record.relative_path)
        stop_event.set()

    report = engine.run(
        callbacks=AnalysisCallbacks(
            on_file=on_file,
            on_cancelled=lambda: cancelled.append(True),
        ),
        cancel_check=stop_event.is_set,
    )

    assert report.is_partial is True
    assert report.findings == ()
    assert len(emitted) == 1
    assert cancelled == [True]


def test_cancel_between_rules_stops_rules_and_discards_findings(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("a.jpg")
    stop_event = threading.Event()
    called: list[str] = []

    class _TriggerCancelRule(BaseRule):
        rule_id = "trigger_cancel_test"
        scope = Scope.PHOTO
        severity = Severity.INFORMATION

        def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
            called.append("trigger")
            stop_event.set()
            return ()

    class _ForbiddenRule(BaseRule):
        rule_id = "forbidden_after_cancel_test"
        scope = Scope.PHOTO
        severity = Severity.INFORMATION

        def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
            called.append("forbidden")
            return ()

    monkeypatch.setattr(
        analysis_engine, "PHOTO_RULES", (_TriggerCancelRule(), _ForbiddenRule())
    )
    monkeypatch.setattr(analysis_engine, "DATASET_RULES", ())
    cancelled: list[bool] = []
    findings: list[Any] = []

    report = AnalysisEngine(
        default_cfg, dataset_dir, client=fake_exiftool_client
    ).run(
        callbacks=AnalysisCallbacks(
            on_finding=findings.append,
            on_cancelled=lambda: cancelled.append(True),
        ),
        cancel_check=stop_event.is_set,
    )

    assert report.is_partial is True
    assert report.findings == ()
    assert findings == []
    assert called == ["trigger"]
    assert cancelled == [True]


def test_cancel_after_rules_discards_findings_before_emission(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("a.jpg")
    stop_event = threading.Event()
    engine = AnalysisEngine(default_cfg, dataset_dir, client=fake_exiftool_client)
    real_run_rules = engine._run_rules

    def run_rules_then_cancel(*args, **kwargs):
        findings = real_run_rules(*args, **kwargs)
        stop_event.set()
        return findings

    monkeypatch.setattr(engine, "_run_rules", run_rules_then_cancel)
    emitted_findings: list[Any] = []
    cancelled: list[bool] = []

    report = engine.run(
        callbacks=AnalysisCallbacks(
            on_finding=emitted_findings.append,
            on_cancelled=lambda: cancelled.append(True),
        ),
        cancel_check=stop_event.is_set,
    )

    assert report.is_partial is True
    assert report.findings == ()
    assert emitted_findings == []
    assert cancelled == [True]


def test_engine_can_be_rerun_after_cancellation(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
) -> None:
    make_jpeg("a.jpg")
    engine = AnalysisEngine(default_cfg, dataset_dir, client=fake_exiftool_client)

    partial = engine.run(cancel_check=lambda: True)
    assert partial.is_partial is True

    full = engine.run(cancel_check=lambda: False)
    assert full.is_partial is False
    assert len(full.photos) == 1


# ---------------------------------------------------------------------------
# Isolation des règles & validation de configuration
# ---------------------------------------------------------------------------


def test_run_rules_isolates_failing_rule_and_refreshes_context_for_mixed_equipment(
    monkeypatch: pytest.MonkeyPatch,
    default_cfg: dict[str, Any],
) -> None:
    class _OkPhotoRule(BaseRule):
        rule_id = "ok_photo_test_rule"
        scope = Scope.PHOTO
        severity = Severity.INFORMATION

        def evaluate(self, context: RuleContext):
            return (self.finding("photo ok", recommendation=""),)

    class _BrokenRule(BaseRule):
        rule_id = "broken_test_rule"
        scope = Scope.PHOTO
        severity = Severity.ATTENTION

        def evaluate(self, context: RuleContext):
            raise RuntimeError("panne simulée")

    class _RecorderRule(BaseRule):
        rule_id = "recorder_test_rule"
        scope = Scope.DATASET
        severity = Severity.INFORMATION

        def evaluate(self, context: RuleContext):
            seen_findings.append([f.rule_id for f in context.findings])
            return (self.finding("ok", recommendation=""),)

    seen_findings: list[list[str]] = []
    monkeypatch.setattr(analysis_engine, "PHOTO_RULES", (_OkPhotoRule(), _BrokenRule()))
    monkeypatch.setattr(
        analysis_engine,
        "DATASET_RULES",
        (
            next(r for r in analysis_engine.DATASET_RULES if r.rule_id == "multi_camera"),
            next(r for r in analysis_engine.DATASET_RULES if r.rule_id == "focal_variation"),
            next(r for r in analysis_engine.DATASET_RULES if r.rule_id == "mixed_equipment"),
            _RecorderRule(),
        ),
    )

    photos = (
        make_photo("a.jpg", camera_make="Canon", camera_model="R5", focal_length_mm=35.0),
        make_photo("b.jpg", camera_make="Sony", camera_model="A7", focal_length_mm=50.0),
    )
    ctx = RuleContext(config=default_cfg, photos=photos, stats=make_stats())
    errors: list[str] = []

    findings = AnalysisEngine._run_rules(ctx, lambda msg, **_kw: errors.append(msg))
    rule_ids = [f.rule_id for f in findings]

    assert len(errors) == 1
    assert "broken_test_rule" in errors[0]
    assert "ok_photo_test_rule" in rule_ids
    assert "multi_camera" in rule_ids
    assert "focal_variation" in rule_ids
    assert "mixed_equipment" in rule_ids
    assert "recorder_test_rule" in rule_ids
    # Le contexte transmis à la dernière règle reflète les constats photo puis dataset déjà produits.
    assert seen_findings == [
        ["ok_photo_test_rule", "multi_camera", "focal_variation", "mixed_equipment"]
    ]


def test_run_rules_discards_partial_output_from_failing_generator_rule(
    monkeypatch: pytest.MonkeyPatch,
    default_cfg: dict[str, Any],
) -> None:
    class _PartiallyBrokenRule(BaseRule):
        rule_id = "partial_generator_rule"
        scope = Scope.PHOTO
        severity = Severity.ATTENTION

        def evaluate(self, context: RuleContext):
            yield self.finding("signalement partiel", recommendation="")
            raise RuntimeError("erreur après yield")

    monkeypatch.setattr(analysis_engine, "PHOTO_RULES", (_PartiallyBrokenRule(),))
    monkeypatch.setattr(analysis_engine, "DATASET_RULES", ())

    ctx = RuleContext(config=default_cfg, photos=(make_photo("a.jpg"),), stats=make_stats())
    errors: list[str] = []

    findings = AnalysisEngine._run_rules(ctx, lambda msg, **_kw: errors.append(msg))

    assert findings == ()
    assert len(errors) == 1
    assert "partial_generator_rule" in errors[0]


@pytest.mark.parametrize(
    ("key", "bad_value"),
    [
        ("max_workers", True),
        ("max_workers", 0),
        ("max_workers", -1),
        ("max_decode_memory_mb", False),
        ("max_decode_memory_mb", 0),
        ("max_decode_memory_mb", -1),
        ("max_image_pixels", True),
        ("max_image_pixels", 0),
        ("max_image_pixels", -1),
    ],
)
def test_run_rejects_invalid_bool_or_nonpositive_worker_and_memory_settings(
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    key: str,
    bad_value: Any,
) -> None:
    make_jpeg("a.jpg")
    default_cfg["analysis"][key] = bad_value
    engine = AnalysisEngine(default_cfg, dataset_dir, client=fake_exiftool_client)

    with pytest.raises(ValueError):
        engine.run()


# ---------------------------------------------------------------------------
# Entrée CLI
# ---------------------------------------------------------------------------


def test_cli_main_writes_valid_json_and_handles_invalid_inputs(
    tmp_path: Path,
    dataset_dir: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_json = tmp_path / "out" / "report.json"

    # Configuration invalide -> code retour 2 sans fichier produit.
    def _raise_config_error() -> Any:
        raise ConfigError("config invalide")

    monkeypatch.setattr(analysis_engine, "load_config", _raise_config_error)
    assert engine_cli_main([str(dataset_dir), "--json", str(out_json)]) == 2
    assert not out_json.exists()

    default_cfg["logging"]["path"] = str(tmp_path / "logs")
    monkeypatch.setattr(analysis_engine, "load_config", lambda: deep_freeze(default_cfg))
    monkeypatch.setattr(
        analysis_engine.ExifToolClient,
        "from_config",
        classmethod(lambda _cls, _cfg: fake_exiftool_client),
    )

    # Dossier absent -> code retour 2 sans fichier produit.
    missing_rc = engine_cli_main([str(tmp_path / "missing"), "--json", str(out_json)])
    assert missing_rc == 2
    assert not out_json.exists()

    # Dossier sans image candidate -> code retour 2.
    empty_rc = engine_cli_main([str(dataset_dir), "--json", str(out_json)])
    assert empty_rc == 2
    assert not out_json.exists()

    # Dossier valide -> JSON v1 écrit atomiquement (UTF-8 sans BOM).
    make_jpeg("photo.jpg")
    ok_rc = engine_cli_main([str(dataset_dir), "--json", str(out_json)])
    assert ok_rc == 0
    raw = out_json.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    payload = json.loads(raw.decode("utf-8"))
    assert payload["schema_version"] == 1
    assert payload["app_version"] == APP_VERSION
    assert payload["summary"]["images_supported"] == 1
    assert payload["photos"][0]["relative_path"] == "photo.jpg"
    assert payload["read_check"] is not None
    assert payload["read_check"]["configured"] == "auto"
    assert payload["read_check"]["effective"] == "full"
    assert payload["read_check"]["reason"] == "auto_cost_below_budget"
    assert len(payload["read_check"]) == 7