"""Tests des modèles de données immuables (``core/models.py``)."""

from __future__ import annotations

import gc
import weakref
from collections import UserDict
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from core.models import (
    ANOMALY_RESULTS,
    BENIGN_PREPARATION_RESULTS,
    ORIENTATION_LABELS,
    PHOTO_STATUS_LABELS,
    SEVERITY_LABELS,
    SEVERITY_ORDER,
    TEMPORAL_BASES,
    AnalysisStats,
    DatasetReport,
    DatedEntry,
    ExifEditSummary,
    ExifToolRunStatus,
    Finding,
    GpsData,
    GpsState,
    Orientation,
    PhotoRecord,
    PhotoStatus,
    PreparationOperation,
    PreparationPrecheck,
    PreparationSummary,
    ReadResult,
    RuleContext,
    ScanSummary,
    Scope,
    Severity,
    TemporalCohort,
    camera_display_label,
    has_usable_metashape_operations,
    is_naive_datetime,
    is_operation_usable_for_metashape,
)
from tests.factories import (
    make_cohort,
    make_context,
    make_dated,
    make_exif_edit_summary,
    make_exiftool_status,
    make_finding,
    make_gps,
    make_operation,
    make_photo,
    make_precheck,
    make_preparation_summary,
    make_report,
    make_stats,
    make_summary,
)


class _NullOffsetTz(tzinfo):
    """Fuseau horaire ambigu dont ``utcoffset()`` retourne ``None``."""

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return None


# ---------------------------------------------------------------------------
# Enums, ordre de sévérité et dictionnaires de libellés
# ---------------------------------------------------------------------------


def test_enums_values_and_str_compatibility() -> None:
    assert [r.value for r in ReadResult] == [
        "ok",
        "metadata_only",
        "unreadable",
        "unsupported",
    ]
    assert [s.value for s in PhotoStatus] == [
        "to_review",
        "kept",
        "rejected",
        "unusable",
    ]
    assert [s.value for s in Severity] == [
        "information",
        "attention",
        "avertissement",
        "problematique",
    ]
    assert [s.value for s in Scope] == ["photo", "dataset"]
    assert [o.value for o in Orientation] == [
        "landscape",
        "portrait",
        "square_or_other",
    ]
    assert [g.value for g in GpsState] == ["absent", "ok", "incomplete"]
    assert isinstance(Severity.PROBLEMATIQUE, str)
    assert Severity.PROBLEMATIQUE == "problematique"


def test_severity_order_and_frozen_labels() -> None:
    assert SEVERITY_ORDER == (
        "problematique",
        "avertissement",
        "attention",
        "information",
    )
    assert set(SEVERITY_ORDER) == {s.value for s in Severity}

    assert set(ORIENTATION_LABELS) == {o.value for o in Orientation}
    assert set(PHOTO_STATUS_LABELS) == {s.value for s in PhotoStatus}
    assert set(SEVERITY_LABELS) == {s.value for s in Severity}
    assert SEVERITY_LABELS[Severity.PROBLEMATIQUE.value] == "Problématique"

    for labels in (ORIENTATION_LABELS, PHOTO_STATUS_LABELS, SEVERITY_LABELS):
        assert isinstance(labels, MappingProxyType)
        with pytest.raises(TypeError):
            labels["extra"] = "valeur"  # type: ignore[index]


# ---------------------------------------------------------------------------
# camera_display_label
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("make", "model", "expected"),
    [
        (None, None, None),
        ("", "   ", None),
        ("  Canon  ", None, "Canon"),
        (None, "  EOS   550D ", "EOS 550D"),
        ("Sony", "sony", "sony"),
        ("Canon", "canon  EOS   550D", "canon EOS 550D"),
        ("Canon", "EOS 550D", "Canon EOS 550D"),
        ("Canon", "CanonEOS", "Canon CanonEOS"),
        ("  DJI ", "FC6310", "DJI FC6310"),
    ],
)
def test_camera_display_label(
    make: str | None, model: str | None, expected: str | None
) -> None:
    assert camera_display_label(make, model) == expected


# ---------------------------------------------------------------------------
# Immuabilité, slots et gel profond
# ---------------------------------------------------------------------------


def test_all_models_are_frozen_and_slotted() -> None:
    instances = [
        (make_gps(), "latitude", 0.0),
        (make_photo(), "filename", "other.jpg"),
        (make_finding(), "message", "other"),
        (make_summary(), "total_files_detected", 99),
        (make_dated("a.jpg", datetime(2026, 1, 1)), "relative_path", "b.jpg"),
        (make_cohort(), "base", "offset-aware"),
        (make_exiftool_status(), "available", False),
        (make_stats(), "dates_missing_count", 5),
        (make_context(), "photos", ()),
        (make_report(), "is_partial", True),
        (make_operation(), "status", "Rejected"),
        (make_preparation_summary(), "is_cancelled", True),
        (make_precheck(), "can_proceed", False),
        (make_exif_edit_summary(), "failed_count", 1),
    ]
    for obj, attr, new_val in instances:
        assert not hasattr(obj, "__dict__"), f"{type(obj).__name__} ne doit pas avoir __dict__"
        with pytest.raises(FrozenInstanceError):
            setattr(obj, attr, new_val)


# ---------------------------------------------------------------------------
# PhotoRecord & GpsData
# ---------------------------------------------------------------------------


def test_photo_record_coerces_enums_and_warnings() -> None:
    photo = PhotoRecord(
        relative_path="a.jpg",
        filename="a.jpg",
        extension=".jpg",
        size_bytes=123,
        mtime=1.0,
        mtime_ns=1_000_000_000,
        format="JPEG",
        width_raw=100,
        height_raw=50,
        width_effective=100,
        height_effective=50,
        orientation="landscape",  # type: ignore[arg-type]
        read_result="ok",  # type: ignore[arg-type]
        read_error=None,
        gps=GpsData(48.8, 2.3),
        gps_state="ok",  # type: ignore[arg-type]
        exif_warnings="avertissement unique",  # type: ignore[arg-type]
        camera_make="Canon",
        camera_model="Canon EOS R5",
    )
    assert photo.orientation is Orientation.LANDSCAPE
    assert photo.read_result is ReadResult.OK
    assert photo.gps_state is GpsState.OK
    assert photo.exif_warnings == ("avertissement unique",)
    assert photo.has_gps is True
    assert photo.camera_label == "Canon EOS R5"

    photo_no_warnings = make_photo(exif_warnings=None)
    assert photo_no_warnings.exif_warnings == ()


def test_gps_data_and_photo_record_accept_unvalidated_values_at_instantiation() -> None:
    gps = GpsData(latitude=95.0, longitude=-200.0)
    assert gps.altitude_m is None

    photo = make_photo(iso=0, camera_make="")
    assert photo.iso == 0
    assert photo.camera_make == ""


def test_photo_record_has_gps_requires_ok_state_and_coordinates() -> None:
    assert make_photo(gps=make_gps(), gps_state=GpsState.OK).has_gps is True
    assert make_photo(gps=None, gps_state=GpsState.OK).has_gps is False
    assert make_photo(gps=make_gps(), gps_state=GpsState.INCOMPLETE).has_gps is False
    assert make_photo(gps=make_gps(), gps_state=GpsState.ABSENT).has_gps is False


@pytest.mark.parametrize(
    ("kwargs", "exc_type"),
    [
        ({"orientation": "diagonal"}, ValueError),
        ({"orientation": 123}, TypeError),
        ({"read_result": "unknown"}, ValueError),
        ({"read_result": 1}, TypeError),
        ({"gps_state": "bad"}, ValueError),
        ({"gps_state": None}, TypeError),
        ({"exif_warnings": b"raw"}, TypeError),
        ({"exif_warnings": bytearray(b"raw")}, TypeError),
        ({"exif_warnings": ["ok", 42]}, TypeError),
    ],
)
def test_photo_record_rejects_invalid_coercions(
    kwargs: dict, exc_type: type[Exception]
) -> None:
    with pytest.raises(exc_type):
        make_photo(**kwargs)


# ---------------------------------------------------------------------------
# Finding & cache weakref
# ---------------------------------------------------------------------------


def test_finding_freezes_details_coerces_fields_and_checks_affects() -> None:
    source_details: dict[str, Any] = {"nested": {"items": [1, 2]}, "count": 3}
    finding = Finding(
        rule_id="high_iso",
        severity="avertissement",  # type: ignore[arg-type]
        scope="photo",  # type: ignore[arg-type]
        message="ISO élevé",
        details=source_details,
        # La coercion d'un itérable non tuple est précisément testée ici.
        affected_files=(x for x in ["b.jpg", "a.jpg"]),  # type: ignore[arg-type]
    )
    source_details["count"] = 999
    source_details["nested"]["items"].append(3)

    assert finding.severity is Severity.AVERTISSEMENT
    assert finding.scope is Scope.PHOTO
    assert isinstance(finding.details, MappingProxyType)
    assert isinstance(finding.details["nested"], MappingProxyType)
    assert finding.details["nested"]["items"] == (1, 2)
    assert finding.details["count"] == 3
    assert finding.affected_files == ("b.jpg", "a.jpg")

    with pytest.raises(TypeError):
        finding.details["count"] = 0  # type: ignore[index]

    assert finding.affects("a.jpg") is True
    assert finding.affects("a.jpg") is True  # second appel via cache
    assert finding.affects("c.jpg") is False


def test_finding_supports_custom_mapping_and_str_affected_files() -> None:
    finding = Finding(
        rule_id="r",
        severity=Severity.INFORMATION,
        scope=Scope.DATASET,
        message="m",
        details=UserDict({"k": [1]}),
        affected_files="only.jpg",  # type: ignore[arg-type]
    )
    assert isinstance(finding.details, MappingProxyType)
    assert finding.details["k"] == (1,)
    assert finding.affected_files == ("only.jpg",)


@pytest.mark.parametrize(
    ("kwargs", "exc_type"),
    [
        ({"severity": "critique"}, ValueError),
        ({"severity": 1}, TypeError),
        ({"scope": "global"}, ValueError),
        ({"scope": None}, TypeError),
        ({"details": [("a", 1)]}, TypeError),
        ({"details": None}, TypeError),
        ({"affected": b"a.jpg"}, TypeError),
        ({"affected": ["a.jpg", 99]}, TypeError),
    ],
)
def test_finding_rejects_invalid_inputs(
    kwargs: dict, exc_type: type[Exception]
) -> None:
    with pytest.raises(exc_type):
        make_finding(**kwargs)


def test_finding_affects_cache_does_not_leak_references() -> None:
    finding = make_finding(affected=["a.jpg", "b.jpg"])
    ref = weakref.ref(finding)
    assert finding.affects("a.jpg") is True
    del finding
    gc.collect()
    assert ref() is None


# ---------------------------------------------------------------------------
# TemporalCohort
# ---------------------------------------------------------------------------


def test_temporal_cohort_sorts_entries_recomputes_deltas_and_labels() -> None:
    t0 = datetime(2026, 1, 1, 10, 0, 0)
    t1 = datetime(2026, 1, 1, 10, 0, 2, 500_000)
    t2 = t1

    cohort = TemporalCohort(
        base="naive",
        entries=(
            make_dated("c.jpg", t1, refined=t2),
            make_dated("b.jpg", t1, refined=t1),
            make_dated("a.jpg", t0, refined=t0),
        ),
        deltas_s=(999.0,),  # doit être ignoré et recalculé
    )
    assert TEMPORAL_BASES == ("offset-aware", "naive")
    assert cohort.count == 3
    assert [e.relative_path for e in cohort.entries] == ["a.jpg", "b.jpg", "c.jpg"]
    assert cohort.deltas_s == (2.5, 0.0)
    assert cohort.base_label == "dates locales sans décalage"

    empty = TemporalCohort(base="offset-aware")
    assert empty.count == 0
    assert empty.deltas_s == ()
    assert empty.base_label == "dates avec décalage horaire explicite"

    single = TemporalCohort(base="naive", entries=(make_dated("a.jpg", t0),))
    assert single.count == 1
    assert single.deltas_s == ()


def test_temporal_cohort_offset_aware_compares_by_utc_instant() -> None:
    utc = UTC
    plus2 = timezone(timedelta(hours=2))
    t_utc = datetime(2026, 1, 1, 10, 0, 0, tzinfo=utc)
    # 11:30+02:00 correspond à 09:30 UTC (donc 1800 s AVANT 10:00 UTC)
    t_earlier_utc = datetime(2026, 1, 1, 11, 30, 0, tzinfo=plus2)

    cohort = TemporalCohort(
        base="offset-aware",
        entries=(
            make_dated("later.jpg", t_utc),
            make_dated("earlier.jpg", t_earlier_utc),
        ),
    )
    assert [e.relative_path for e in cohort.entries] == ["earlier.jpg", "later.jpg"]
    assert cohort.deltas_s == (1800.0,)


def test_temporal_cohort_validation_rejects_bad_base_and_mixed_awareness() -> None:
    with pytest.raises(ValueError, match="Base temporelle inconnue"):
        TemporalCohort(base="utc")

    naive_dt = datetime(2026, 1, 1, 10, 0, 0)
    aware_dt = datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC)
    ambiguous_dt = datetime(2026, 1, 1, 10, 0, 0, tzinfo=_NullOffsetTz())

    with pytest.raises(ValueError, match="mêler dates naïves et offset-aware"):
        TemporalCohort(
            base="naive",
            entries=(make_dated("a.jpg", naive_dt), make_dated("b.jpg", aware_dt)),
        )

    with pytest.raises(ValueError, match="mêler dates naïves et offset-aware"):
        TemporalCohort(
            base="offset-aware",
            entries=(make_dated("a.jpg", aware_dt), make_dated("b.jpg", ambiguous_dt)),
        )


def test_is_naive_datetime_public_predicate_handles_null_offset_tz() -> None:
    assert is_naive_datetime(datetime(2026, 1, 1, 10, 0, 0)) is True
    assert is_naive_datetime(datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC)) is False
    assert is_naive_datetime(datetime(2026, 1, 1, 10, 0, 0, tzinfo=_NullOffsetTz())) is True


# ---------------------------------------------------------------------------
# ExifToolRunStatus, AnalysisStats, RuleContext, DatasetReport
# ---------------------------------------------------------------------------


def test_exiftool_status_and_analysis_stats() -> None:
    default_stats = AnalysisStats(
        exposure_time_median_s=None,
        exposure_time_sample_count=0,
    )
    assert default_stats.exiftool == ExifToolRunStatus(available=False)
    assert default_stats.photos_without_valid_date == 0

    status = ExifToolRunStatus(
        available=True,
        failed_batches=1,
        cause="timeout",
        affected_files="a.jpg",  # type: ignore[arg-type]
    )
    assert status.affected_files == ("a.jpg",)

    stats = AnalysisStats(
        exposure_time_median_s=0.01,
        exposure_time_sample_count=4,
        cohorts=(c for c in [make_cohort()]),  # type: ignore[arg-type]
        dates_missing_count=3,
        dates_unparseable_count=2,
        exiftool=status,
        ignored_files=["notes.txt"],  # type: ignore[arg-type]
    )
    assert isinstance(stats.cohorts, tuple) and len(stats.cohorts) == 1
    assert stats.ignored_files == ("notes.txt",)
    assert stats.photos_without_valid_date == 5


def test_rule_context_sorts_freezes_and_with_findings_reuses_inputs() -> None:
    raw_cfg = {"analysis": {"burst_min_length": 3}}
    ctx = RuleContext(
        config=raw_cfg,
        photos=(make_photo("z.jpg"), make_photo("a.jpg")),
        stats=make_stats(),
        findings=[make_finding("r1")],  # type: ignore[arg-type]
    )
    raw_cfg["analysis"]["burst_min_length"] = 99
    assert [p.relative_path for p in ctx.photos] == ["a.jpg", "z.jpg"]
    assert ctx.config["analysis"]["burst_min_length"] == 3
    assert isinstance(ctx.findings, tuple) and len(ctx.findings) == 1

    f2 = make_finding("r2")
    cloned = ctx.with_findings(item for item in [f2])
    assert cloned.config is ctx.config
    assert cloned.photos is ctx.photos
    assert cloned.stats is ctx.stats
    assert cloned.findings == (f2,)


def test_dataset_report_sorts_indexes_counts_and_evicts_cache() -> None:
    f1 = make_finding("r1", Severity.PROBLEMATIQUE, ("b.jpg", "a.jpg"))
    f2 = make_finding("r2", Severity.ATTENTION, ("a.jpg",))
    f3 = make_finding("r3", Severity.INFORMATION, ())

    report = DatasetReport(
        source_path=Path("ds"),
        default_dataset_name="ds",
        generated_at=datetime(2026, 1, 1, tzinfo=UTC),
        app_version="1.0.0",
        analysis_config={"scan": {"exts": [".jpg"]}},
        summary=make_summary(),
        photos=(make_photo("b.jpg"), make_photo("a.jpg")),
        findings=[f1, f2, f3],  # type: ignore[arg-type]
        ignored_files="readme.txt",  # type: ignore[arg-type]
    )
    assert [p.relative_path for p in report.photos] == ["a.jpg", "b.jpg"]
    assert isinstance(report.analysis_config, MappingProxyType)
    assert report.analysis_config["scan"]["exts"] == (".jpg",)
    assert report.ignored_files == ("readme.txt",)

    assert report.findings_for("a.jpg") == (f1, f2)
    assert report.findings_for("b.jpg") == (f1,)
    assert report.findings_for("absent.jpg") == ()

    counts = report.counts_by_severity()
    assert isinstance(counts, dict)
    assert counts == {
        "problematique": 1,
        "avertissement": 0,
        "attention": 1,
        "information": 1,
    }
    # Le dictionnaire retourné est volontairement mutable sans affecter le rapport.
    counts["problematique"] = 99
    assert report.counts_by_severity()["problematique"] == 1

    ref = weakref.ref(report)
    del report
    gc.collect()
    assert ref() is None


# ---------------------------------------------------------------------------
# Préparation & exploitabilité Metashape
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "result", "expected"),
    [
        ("Accepted", "renamed", True),
        ("Accepted", "skipped_already_done", True),
        ("Accepted", "moved", False),
        ("Accepted", "skipped_destination_mismatch", False),
        ("Accepted", "failed_io", False),
        ("Rejected", "moved", False),
        ("Rejected", "renamed", False),
        ("Unreadable", "moved", False),
    ],
)
def test_is_operation_usable_for_metashape(
    status: str, result: str, expected: bool
) -> None:
    assert is_operation_usable_for_metashape(status, result) is expected


def test_has_usable_metashape_operations_append_only_and_empty_source_fallback() -> None:
    # La dernière opération pour a.jpg annule son exploitabilité précédente.
    assert (
        has_usable_metashape_operations(
            [
                ("a.jpg", "Accepted", "renamed"),
                ("a.jpg", "Accepted", "skipped_destination_mismatch"),
            ]
        )
        is False
    )
    # À l'inverse, une reprise qui renomme rend la source exploitable.
    assert (
        has_usable_metashape_operations(
            [
                ("a.jpg", "Accepted", "skipped_source_missing"),
                ("a.jpg", "Accepted", "renamed"),
            ]
        )
        is True
    )
    # Chemin vide : repli sur l'index de ligne (la 2e ligne n'écrase pas la 1re).
    assert (
        has_usable_metashape_operations(
            [
                ("", "Accepted", "renamed"),
                ("", "Rejected", "moved"),
            ]
        )
        is True
    )


def test_preparation_summary_anomalies_success_and_metashape_usability() -> None:
    op_ok = make_operation("a.jpg", "Accepted", "renamed", destination_relative_path="ds_01.jpg")
    op_kept = make_operation("b.jpg", "Accepted", "skipped_already_done", destination_relative_path="b.jpg")
    op_moved = make_operation("c.jpg", "Rejected", "moved", destination_relative_path="_Rejected/c.jpg")

    clean = make_preparation_summary(operations=(op_ok, op_kept, op_moved))
    assert clean.anomaly_operations() == ()
    assert clean.is_successful() is True
    assert clean.is_usable_for_metashape() is True

    cancelled = make_preparation_summary(operations=(op_ok,), is_cancelled=True)
    assert cancelled.is_successful() is False

    failed_count_only = make_preparation_summary(operations=(), failed_count=1)
    assert failed_count_only.is_successful() is False

    # Toutes les anomalies : ANOMALY_RESULTS, failed_*, ou statut inconnu
    anomaly_results = [*ANOMALY_RESULTS, "failed_permission", "unexpected_status"]
    for res in anomaly_results:
        assert res not in BENIGN_PREPARATION_RESULTS
        op_bad = make_operation("x.jpg", "Accepted", res)
        summary = make_preparation_summary(operations=(op_ok, op_bad))
        assert summary.anomaly_operations() == (op_bad,)
        assert summary.is_successful() is False

    # Journal append-only : a.jpg renommée puis mise en anomalie -> plus exploitable
    reverted = make_preparation_summary(
        operations=(
            op_ok,
            make_operation("a.jpg", "Accepted", "skipped_destination_mismatch"),
        )
    )
    assert reverted.is_usable_for_metashape() is False


def test_preparation_summary_archived_dirs_validation_and_resume_invariant() -> None:
    single = make_preparation_summary(archived_dirs="_prep_2026")  # type: ignore[arg-type]
    assert single.archived_dirs == ("_prep_2026",)

    resumed = make_preparation_summary(is_resume=True, archived_dirs=())
    assert resumed.archived_dirs == ()

    with pytest.raises(ValueError, match="une reprise n'archive jamais"):
        make_preparation_summary(is_resume=True, archived_dirs=("_prep_2026",))

    with pytest.raises(TypeError):
        make_preparation_summary(archived_dirs=b"_prep_2026")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "   ",
        ".",
        "..",
        "a/b",
        "a\\b",
        "a\x00b",
        "a\nb",
        "dir ",
        "dir.",
        "C:dir",
        "CON",
        "nul.txt",
        "COM1",
        "LPT9.bak",
        123,
    ],
)
def test_preparation_summary_rejects_unsafe_archived_dir_names(
    bad_name: object,
) -> None:
    with pytest.raises(ValueError, match="noms simples"):
        make_preparation_summary(archived_dirs=(bad_name,))  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# PreparationPrecheck & construction directe des dataclasses
# ---------------------------------------------------------------------------


def test_preparation_precheck_properties() -> None:
    clean = make_precheck(
        can_proceed=True,
        rejected_exists=False,
        prep_dir_exists=True,  # _prep seul (ex. rapports/EXIF) ne bloque pas
        rename_mapping_readable=False,
        plan_readable=False,
    )
    assert clean.resume_possible is False
    assert clean.artifact_exists is False

    only_csv = make_precheck(
        can_proceed=False,
        prep_dir_exists=True,
        rename_mapping_readable=True,
        plan_readable=False,
    )
    assert only_csv.resume_possible is False
    assert only_csv.artifact_exists is True

    resumable = make_precheck(
        can_proceed=False,
        prep_dir_exists=True,
        rename_mapping_readable=True,
        plan_readable=True,
    )
    assert resumable.resume_possible is True
    assert resumable.artifact_exists is True

    blocked_without_readable_artifacts = make_precheck(
        can_proceed=False,
        rejected_exists=False,
        rename_mapping_readable=False,
        plan_readable=False,
    )
    assert blocked_without_readable_artifacts.artifact_exists is True

    rejected_only = make_precheck(can_proceed=True, rejected_exists=True)
    assert rejected_only.artifact_exists is True


def test_direct_dataclass_construction_and_defaults() -> None:
    scan = ScanSummary(
        total_files_detected=10,
        images_supported=8,
        non_image_files_ignored=2,
        unreadable_files=1,
        total_volume_bytes=4096,
    )
    assert scan.total_volume_bytes == 4096

    dt = datetime(2026, 1, 1, 12, 0, 0)
    dated = DatedEntry(
        relative_path="a.jpg",
        datetime_original=dt,
        refined=dt,
        subsec=None,
    )
    assert dated.subsec is None

    op = PreparationOperation(
        timestamp="2026-01-01T12:00:00+00:00",
        status="Accepted",
        source_relative_path="a.jpg",
        source_name="a.jpg",
        source_size_bytes=10,
        source_mtime_ns=1,
        source_integrity_fingerprint=None,
        source_quick_hash=None,
        source_sha256_full=None,
        destination_relative_path="ds_01.jpg",
        destination_name="ds_01.jpg",
        operation_result="renamed",
        operation_error="",
    )
    assert op.destination_name == "ds_01.jpg"

    prep = PreparationSummary(
        prepared_at=dt,
        is_resume=False,
        archived_dirs=(),
        source_path=Path("ds"),
        prep_dir=Path("ds/_prep"),
        accepted_count=1,
        rejected_count=0,
        unreadable_count=0,
        renamed_count=1,
        moved_count=0,
        failed_count=0,
        skipped_count=0,
    )
    assert prep.operations == ()
    assert prep.is_cancelled is False

    precheck = PreparationPrecheck(
        can_proceed=True,
        rejected_exists=False,
        prep_dir_exists=False,
        rename_mapping_readable=False,
        plan_readable=False,
        message="ok",
    )
    assert precheck.message == "ok"

    exif_sum = ExifEditSummary(
        operation="export_gps",
        processed_count=2,
        skipped_no_gps_count=1,
        skipped_unsupported_count=0,
        failed_count=0,
        export_file=Path("ds/_prep/reports/geo.csv"),
        mapping_file=Path("ds/_prep/exif_edit_mapping.csv"),
    )
    assert exif_sum.export_file == Path("ds/_prep/reports/geo.csv")
    assert exif_sum.global_error == ""
    with_unprocessed = make_exif_edit_summary(unprocessed_files=["a.jpg"])
    assert with_unprocessed.unprocessed_files == ("a.jpg",)