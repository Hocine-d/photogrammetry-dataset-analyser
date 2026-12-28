"""Fabriques partagées pour les tests (objets immuables du domaine).

Module pur (sans Qt ni accès disque) aligné sur ``core/``,
``readers/``, ``services/dataset_preparer.py``,
``services/metashape_launcher.py`` et ``services/report_generator.py``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from config.defaults import default_config
from config.loader import analysis_config_view
from core import APP_VERSION
from core.decisions import DecisionSnapshot
from core.duplicates import DuplicateGroupPlan, DuplicatePlan, FileIdentity
from core.models import (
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
)
from rules.base_rule import SWAP_ORIENTATION_TAGS
from services.dataset_preparer import PlannedOperation, PreparationPlan
from services.metashape_launcher import (
    ImportArtifacts,
    MetashapeEdition,
    MetashapeInstallation,
    MetashapeResult,
)
from services.report_generator import ExportResult


def make_gps(**overrides: Any) -> GpsData:
    values: dict[str, Any] = {
        "latitude": 48.8566,
        "longitude": 2.3522,
        "altitude_m": 100.0,
    }
    values.update(overrides)
    return GpsData(**values)


def _derive_orientation(
    width_eff: int | None, height_eff: int | None
) -> Orientation | None:
    if width_eff is None or height_eff is None:
        return None
    if width_eff > height_eff:
        return Orientation.LANDSCAPE
    if width_eff < height_eff:
        return Orientation.PORTRAIT
    return Orientation.SQUARE_OR_OTHER


def make_photo(relative_path: str = "a.jpg", **overrides: Any) -> PhotoRecord:
    raw_path = Path(relative_path)
    values: dict[str, Any] = {
        "relative_path": relative_path,
        "filename": raw_path.name,
        "extension": raw_path.suffix.lower(),
        "size_bytes": 10,
        "mtime": 0.0,
        "mtime_ns": 0,
        "format": "JPEG",
        "width_raw": 100,
        "height_raw": 50,
        "width_effective": 100,
        "height_effective": 50,
        "orientation": Orientation.LANDSCAPE,
        "read_result": ReadResult.OK,
        "read_error": None,
        "gps_state": GpsState.ABSENT,
    }
    values.update(overrides)

    # Cohérence GPS : fournir gps sans gps_state active automatiquement OK.
    if (
        "gps" in overrides
        and overrides["gps"] is not None
        and "gps_state" not in overrides
    ):
        values["gps_state"] = GpsState.OK

    # Cohérence mtime / mtime_ns lorsque seul l'un des deux est fourni.
    if "mtime_ns" in overrides and "mtime" not in overrides:
        values["mtime"] = int(overrides["mtime_ns"]) / 1_000_000_000
    elif "mtime" in overrides and "mtime_ns" not in overrides:
        values["mtime_ns"] = round(float(overrides["mtime"]) * 1_000_000_000)

    # Cohérence dimensions effectives / orientation si width_raw/height_raw sont modifiés.
    if "width_raw" in overrides or "height_raw" in overrides:
        w_raw = values["width_raw"]
        h_raw = values["height_raw"]
        tag = values.get("orientation_tag")
        if w_raw is not None and h_raw is not None and tag in SWAP_ORIENTATION_TAGS:
            w_eff, h_eff = h_raw, w_raw
        else:
            w_eff, h_eff = w_raw, h_raw
        if "width_effective" not in overrides:
            values["width_effective"] = w_eff
        if "height_effective" not in overrides:
            values["height_effective"] = h_eff
        if "orientation" not in overrides:
            values["orientation"] = _derive_orientation(
                values["width_effective"], values["height_effective"]
            )
    elif (
        ("width_effective" in overrides or "height_effective" in overrides)
        and "orientation" not in overrides
    ):
        values["orientation"] = _derive_orientation(
            values["width_effective"], values["height_effective"]
        )

    return PhotoRecord(**values)


def make_finding(
    rule_id: str = "rule",
    severity: Severity = Severity.INFORMATION,
    affected: Iterable[str] = (),
    **overrides: Any,
) -> Finding:
    values: dict[str, Any] = {
        "rule_id": rule_id,
        "severity": severity,
        "scope": Scope.PHOTO,
        "message": "message",
        "affected_files": tuple(affected),
    }
    values.update(overrides)
    return Finding(**values)


def make_summary(**overrides: int) -> ScanSummary:
    values = {
        "total_files_detected": 0,
        "images_supported": 0,
        "non_image_files_ignored": 0,
        "unreadable_files": 0,
        "total_volume_bytes": 0,
    }
    values.update(overrides)
    return ScanSummary(**values)


def make_report(
    photos: Iterable[PhotoRecord] = (),
    findings: Iterable[Finding] = (),
    **overrides: Any,
) -> DatasetReport:
    photo_tuple = tuple(photos)
    finding_tuple = tuple(findings)
    ignored = tuple(overrides.get("ignored_files", ()))
    if "summary" not in overrides:
        default_summary = ScanSummary(
            total_files_detected=len(photo_tuple) + len(ignored),
            images_supported=len(photo_tuple),
            non_image_files_ignored=len(ignored),
            unreadable_files=sum(
                1 for p in photo_tuple if p.read_result == ReadResult.UNREADABLE
            ),
            total_volume_bytes=sum(p.size_bytes for p in photo_tuple),
        )
    else:
        default_summary = overrides["summary"]

    values: dict[str, Any] = {
        "source_path": Path("dataset"),
        "default_dataset_name": "dataset",
        "generated_at": datetime(2026, 1, 1, tzinfo=UTC),
        "app_version": APP_VERSION,
        "analysis_config": analysis_config_view(default_config()),
        "summary": default_summary,
        "photos": photo_tuple,
        "findings": finding_tuple,
    }
    values.update(overrides)
    return DatasetReport(**values)


def make_operation(
    source_relative_path: str = "a.jpg",
    status: str = "Accepted",
    operation_result: str = "renamed",
    **overrides: Any,
) -> PreparationOperation:
    destination_rel = overrides.get("destination_relative_path")
    destination_name = overrides.get(
        "destination_name",
        Path(destination_rel).name if destination_rel else None,
    )
    values: dict[str, Any] = {
        "timestamp": "2026-01-01T00:00:00+00:00",
        "status": status,
        "source_relative_path": source_relative_path,
        "source_name": Path(source_relative_path).name,
        "source_size_bytes": 1,
        "source_mtime_ns": 1,
        "source_integrity_fingerprint": None,
        "source_quick_hash": None,
        "source_sha256_full": None,
        "destination_relative_path": destination_rel,
        "destination_name": destination_name,
        "operation_result": operation_result,
        "operation_error": "",
    }
    values.update(overrides)
    return PreparationOperation(**values)


def make_preparation_plan(
    operations: Iterable[PlannedOperation] = (),
    **overrides: Any,
) -> PreparationPlan:
    values: dict[str, Any] = {
        "dataset_name": "dataset",
        "integrity_mode": "partial",
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
        "operations": tuple(operations),
        "source_path": Path("dataset"),
    }
    values.update(overrides)
    return PreparationPlan(**values)


def make_preparation_summary(**overrides: Any) -> PreparationSummary:
    ops = tuple(overrides.get("operations", ()))
    derived_counts = {
        "accepted_count": sum(1 for op in ops if op.status == "Accepted"),
        "rejected_count": sum(1 for op in ops if op.status == "Rejected"),
        "unreadable_count": sum(1 for op in ops if op.status == "Unreadable"),
        "renamed_count": sum(1 for op in ops if op.operation_result == "renamed"),
        "moved_count": sum(1 for op in ops if op.operation_result == "moved"),
        "failed_count": sum(
            1 for op in ops if op.operation_result.startswith("failed_")
        ),
        "skipped_count": sum(
            1 for op in ops if op.operation_result.startswith("skipped_")
        ),
    }
    values: dict[str, Any] = {
        "prepared_at": datetime(2026, 1, 1, tzinfo=UTC),
        "is_resume": False,
        "archived_dirs": (),
        "source_path": Path("dataset"),
        "prep_dir": Path("dataset/_prep"),
        **derived_counts,
        "operations": ops,
        "is_cancelled": False,
    }
    values.update(overrides)
    return PreparationSummary(**values)


def make_precheck(**overrides: Any) -> PreparationPrecheck:
    values: dict[str, Any] = {
        "can_proceed": True,
        "rejected_exists": False,
        "prep_dir_exists": False,
        "rename_mapping_readable": False,
        "plan_readable": False,
        "message": "Aucun artefact de préparation préexistant : la préparation peut démarrer.",
    }
    values.update(overrides)
    return PreparationPrecheck(**values)


def make_exif_edit_summary(**overrides: Any) -> ExifEditSummary:
    values: dict[str, Any] = {
        "operation": "export_gps",
        "processed_count": 0,
        "skipped_no_gps_count": 0,
        "skipped_unsupported_count": 0,
        "failed_count": 0,
        "export_file": None,
        "mapping_file": Path("dataset/_prep/exif_edit_mapping.csv"),
        "global_error": "",
        "unprocessed_files": (),
    }
    values.update(overrides)
    return ExifEditSummary(**values)


def make_exiftool_status(**overrides: Any) -> ExifToolRunStatus:
    values: dict[str, Any] = {
        "available": True,
        "failed_batches": 0,
        "cause": None,
        "affected_files": (),
    }
    values.update(overrides)
    return ExifToolRunStatus(**values)


def make_stats(**overrides: Any) -> AnalysisStats:
    values: dict[str, Any] = {
        "exposure_time_median_s": None,
        "exposure_time_sample_count": 0,
        "exiftool": make_exiftool_status(),
    }
    values.update(overrides)
    return AnalysisStats(**values)


def make_context(
    photos: Iterable[PhotoRecord] = (),
    config: Mapping[str, Any] | None = None,
    stats: AnalysisStats | None = None,
    findings: Iterable[Finding] = (),
) -> RuleContext:
    return RuleContext(
        config=config if config is not None else default_config(),
        photos=tuple(photos),
        stats=stats if stats is not None else make_stats(),
        findings=tuple(findings),
    )


def make_dated(
    relative_path: str,
    moment: datetime,
    *,
    refined: datetime | None = None,
    subsec: str | None = None,
) -> DatedEntry:
    return DatedEntry(
        relative_path=relative_path,
        datetime_original=moment,
        refined=refined if refined is not None else moment,
        subsec=subsec,
    )


def make_cohort(
    entries: Iterable[DatedEntry] = (),
    base: str = "naive",
) -> TemporalCohort:
    return TemporalCohort(base=base, entries=tuple(entries))


def make_dated_photos(
    count: int,
    *,
    start: datetime | None = None,
    step_seconds: float = 2.0,
    prefix: str = "img_",
    extension: str = ".jpg",
    **photo_overrides: Any,
) -> tuple[PhotoRecord, ...]:
    """Génère une série ordonnée de photographies datées pour tests temporels/frise."""
    base = start if start is not None else datetime(2026, 1, 1, 10, 0, 0)
    step = timedelta(seconds=step_seconds)
    return tuple(
        make_photo(
            f"{prefix}{idx + 1:03d}{extension}",
            datetime_original=base + idx * step,
            **photo_overrides,
        )
        for idx in range(count)
    )


def make_file_identity(
    relative_path: str = "a.jpg", **overrides: Any
) -> FileIdentity:
    values: dict[str, Any] = {
        "relative_path": relative_path,
        "path": Path("dataset") / relative_path,
        "size_bytes": 100,
        "mtime_ns": 1,
        "integrity_fingerprint": "fp-a",
    }
    values.update(overrides)
    return FileIdentity(**values)


def make_duplicate_group_plan(
    keeper: str = "a.jpg", copies: Iterable[str] = ("b.jpg",)
) -> DuplicateGroupPlan:
    return DuplicateGroupPlan(keeper=keeper, copies=tuple(copies))


def make_duplicate_plan(
    groups: Iterable[DuplicateGroupPlan] = (),
) -> DuplicatePlan:
    return DuplicatePlan(groups=tuple(groups))


def make_decision_snapshot(
    source: DatasetReport | Mapping[str, PhotoStatus] | None = None,
    *,
    default_status: PhotoStatus = PhotoStatus.KEPT,
) -> DecisionSnapshot:
    """Construit un ``DecisionSnapshot`` depuis un mapping ou un ``DatasetReport``."""
    if source is None:
        return DecisionSnapshot({})
    if isinstance(source, DatasetReport):
        statuses = {
            photo.relative_path: (
                PhotoStatus.UNUSABLE
                if photo.read_result == ReadResult.UNREADABLE
                else default_status
            )
            for photo in source.photos
        }
        return DecisionSnapshot(statuses)
    return DecisionSnapshot(source)


def make_metashape_installation(**overrides: Any) -> MetashapeInstallation:
    values: dict[str, Any] = {
        "executable": Path("C:/Program Files/Agisoft/Metashape Pro/metashape.exe"),
        "version": "2.2.1",
        "edition": MetashapeEdition.PRO,
        "source": "standard",
    }
    values.update(overrides)
    return MetashapeInstallation(**values)


def make_import_artifacts(**overrides: Any) -> ImportArtifacts:
    values: dict[str, Any] = {
        "script_path": Path("dataset/_prep/metashape_import.py"),
        "images_path": Path("dataset/_prep/images.txt"),
        "psx_path": Path("dataset/dataset.psx"),
        "image_count": 1,
    }
    values.update(overrides)
    return ImportArtifacts(**values)


def make_metashape_result(**overrides: Any) -> MetashapeResult:
    values: dict[str, Any] = {
        "success": True,
        "message": "Projet créé et ouvert : dataset/dataset.psx",
        "psx_path": Path("dataset/dataset.psx"),
        "imported_count": 1,
        "requested_count": 1,
        "ignored_files": (),
        "has_warnings": False,
        "unsupported_formats": "",
        "ignored_counts_by_ext": (),
        "errors_by_ext": (),
    }
    values.update(overrides)
    return MetashapeResult(**values)


def make_export_result(**overrides: Any) -> ExportResult:
    values: dict[str, Any] = {
        "html_file": Path("dataset/_prep/reports/report_dataset_2026-01-01.html"),
        "json_file": Path("dataset/_prep/reports/report_dataset_2026-01-01.json"),
        "inventory_file": Path("dataset/_prep/reports/inventaire_dataset_2026-01-01.csv"),
        "truncated_rows": 0,
        "total_rows": 0,
    }
    values.update(overrides)
    return ExportResult(**values)