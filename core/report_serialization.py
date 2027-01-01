"""Construction de la structure JSON de :class:`DatasetReport` (v1).

Cette couche appartient au cœur : elle convertit les modèles en
dictionnaires Python prêts pour la sérialisation JSON. Le générateur de
rapports (``services/report_generator.py``) utilise cette structure pour
écrire ``report_<dataset_name>_<AAAA-MM-JJ_HHhMMmSSs>.json`` (UTF-8 sans BOM).

Aucun filtrage par vue n'est appliqué ici : toutes les photographies,
tous les signalements et tous les fichiers ignorés sont conservés.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from core.immutable import to_plain
from core.models import (
    DatasetReport,
    Finding,
    PhotoRecord,
    PhotoStatus,
    ReadResult,
)

#: Version du schéma du rapport JSON.
REPORT_SCHEMA_VERSION = 1


def default_statuses(report: DatasetReport) -> dict[str, str]:
    """Statuts par défaut (``unusable`` ou ``to_review``)."""
    return {
        photo.relative_path: (
            PhotoStatus.UNUSABLE.value
            if photo.read_result == ReadResult.UNREADABLE
            else PhotoStatus.TO_REVIEW.value
        )
        for photo in report.photos
    }


def photo_to_json(
    photo: PhotoRecord,
    status: str,
    rule_ids: Iterable[str],
    include_gps: bool,
) -> dict[str, Any]:
    """Convertit une :class:`PhotoRecord` en ``dict`` JSON.

    Inclut tous les champs de la photographie, ``"status"`` et
    ``"findings"``. ``"gps"`` vaut ``None`` si ``include_gps`` est faux
    ou si ``photo.gps`` est ``None``.
    """
    gps: dict[str, Any] | None = None
    if include_gps and photo.gps is not None:
        gps = {
            "latitude": photo.gps.latitude,
            "longitude": photo.gps.longitude,
            "altitude_m": photo.gps.altitude_m,
        }
    return {
        "relative_path": photo.relative_path,
        "filename": photo.filename,
        "extension": photo.extension,
        "size_bytes": photo.size_bytes,
        "mtime": photo.mtime,
        "mtime_ns": photo.mtime_ns,
        "integrity_fingerprint": photo.integrity_fingerprint,
        "format": photo.format,
        "width_raw": photo.width_raw,
        "height_raw": photo.height_raw,
        "width_effective": photo.width_effective,
        "height_effective": photo.height_effective,
        "orientation": (
            photo.orientation.value
            if photo.orientation is not None
            else None
        ),
        "orientation_tag": photo.orientation_tag,
        "read_result": photo.read_result.value,
        "read_error": photo.read_error,
        "quick_hash": photo.quick_hash,
        "sha256_full": photo.sha256_full,
        "camera": {
            "make": photo.camera_make,
            "model": photo.camera_model,
            "lens_model": photo.lens_model,
        },
        "focal_length_mm": photo.focal_length_mm,
        "focal_length_35mm": photo.focal_length_35mm,
        "aperture_f": photo.aperture_f,
        "iso": photo.iso,
        "exposure_time_s": photo.exposure_time_s,
        # datetime sans offset si l'EXIF n'en fournit pas
        # (aucun fuseau inventé)
        "datetime_original": (
            photo.datetime_original.isoformat()
            if photo.datetime_original is not None
            else None
        ),
        "subsec": photo.subsec,
        "gps": gps,
        "gps_state": photo.gps_state.value,
        "white_balance": photo.white_balance,
        "flash_fired": photo.flash_fired,
        "exif_warnings": list(photo.exif_warnings),
        "status": status,
        "findings": list(rule_ids),
    }


def finding_to_json(finding: Finding) -> dict[str, Any]:
    """Convertit un :class:`Finding` en ``dict`` JSON.

    Normalise ``details`` via :func:`to_plain` et conserve
    ``affected_files`` sans plafond.
    """
    return {
        "rule_id": finding.rule_id,
        "severity": finding.severity.value,
        "scope": finding.scope.value,
        "message": finding.message,
        "details": to_plain(finding.details),
        "affected_files": list(finding.affected_files),
        "recommendation": finding.recommendation,
    }


def report_to_json(
    report: DatasetReport,
    statuses: Mapping[str, str] | None = None,
    include_gps: bool = False,
    include_inventory_csv: bool = True,
) -> dict[str, Any]:
    """Construit le ``dict`` complet du rapport conforme au schéma v1.

    Exclut ``default_dataset_name`` des métadonnées et enregistre
    ``include_inventory_csv`` de façon purement déclarative. Si
    ``statuses`` vaut ``None``, utilise :func:`default_statuses` ; si un
    mapping personnalisé omet une photo, le statut de repli est
    ``"to_review"``.
    """
    if statuses is None:
        statuses = default_statuses(report)

    findings_by_photo: dict[str, list[str]] = {}
    for finding in report.findings:
        for relative_path in finding.affected_files:
            findings_by_photo.setdefault(relative_path, []).append(
                finding.rule_id
            )

    severity_counts = report.counts_by_severity()
    read_check: dict[str, Any] | None = None
    if report.read_check is not None:
        decision = report.read_check
        read_check = {
            "configured": decision.configured,
            "effective": decision.effective,
            "reason": decision.reason,
            "pixel_file_count": decision.pixel_file_count,
            "unknown_dimensions_count": decision.unknown_dimensions_count,
            "estimated_full_seconds": round(decision.estimated_full_seconds, 3),
            "budget_seconds": decision.budget_seconds,
        }
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "generated_at": report.generated_at.isoformat(),
        "app_version": report.app_version,
        "analysis_config": to_plain(report.analysis_config),
        "read_check": read_check,
        "export_options": {
            "include_gps": include_gps,
            "include_inventory_csv": include_inventory_csv,
        },
        "source_path": str(report.source_path),
        "is_partial": report.is_partial,
        "summary": {
            "total_files_detected": report.summary.total_files_detected,
            "images_supported": report.summary.images_supported,
            "non_image_files_ignored": report.summary.non_image_files_ignored,
            "unreadable_files": report.summary.unreadable_files,
            "total_volume_bytes": report.summary.total_volume_bytes,
            "findings_by_severity": {
                "information": severity_counts.get("information", 0),
                "attention": severity_counts.get("attention", 0),
                "avertissement": severity_counts.get("avertissement", 0),
                "problematique": severity_counts.get("problematique", 0),
            },
        },
        "findings": [finding_to_json(f) for f in report.findings],
        "photos": [
            photo_to_json(
                photo,
                statuses.get(photo.relative_path, PhotoStatus.TO_REVIEW.value),
                findings_by_photo.get(photo.relative_path, []),
                include_gps,
            )
            for photo in report.photos
        ],
        "ignored_files": list(report.ignored_files),
    }