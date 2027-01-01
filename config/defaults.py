"""Valeurs par défaut de la configuration.

Ces valeurs sont des valeurs initiales de projet, pas des seuils scientifiques
universels. L'utilisateur peut les modifier via ``config/settings.json`` ; la
configuration d'analyse effective (sections ``scan`` et ``analysis``) est
enregistrée dans les rapports.
"""

from __future__ import annotations

import copy
from types import MappingProxyType
from typing import Any

#: Version du schéma de configuration.
CONFIG_SCHEMA_VERSION = 1

_RAW_DEFAULTS: dict[str, Any] = {
    "schema_version": CONFIG_SCHEMA_VERSION,
    "scan": {
        "follow_symlinks": False,
        "pixel_extensions": [".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp"],
        "metadata_only_extensions": [
            ".heic", ".heif", ".cr2", ".cr3", ".nef", ".arw", ".dng", ".rw2", ".orf", ".raf",
        ],
    },
    "analysis": {
        "aperture_warning_from": 16,
        "high_iso_warning_from": 1600,
        "burst_interval_seconds": 1.0,
        "burst_min_length": 3,
        "max_image_pixels": 250_000_000,
        "max_decode_memory_mb": 2048,
        "detect_exact_duplicates": True,
        "focal_group_rounding_mm": 0.1,
        "slow_shutter_min_s": 0.0333,
        "slow_shutter_factor": 4.0,
        "slow_shutter_min_sample": 10,
        "regularity_run_min_length": 5,
        "regularity_tolerance_ratio": 0.2,
        "regularity_break_factor": 5.0,
        "regularity_significant_coverage": 0.2,
        "read_check_mode": "auto",
        "max_workers": None,
        "io_workers": None,
    },
    "exiftool": {
        "batch_size": 200,
        "timeout_seconds": 120,
        "write_timeout_seconds": 60,
        "read_transport": "stay_open",
        "read_workers": None,
        "write_workers": None,
        "read_chunk_size": 50,
        "stay_open_timeout_seconds": 30.0,
    },
    "preparation": {
        "move_rejected_to": "_Rejected",
        "move_unreadable_to": "_Rejected/Unreadable",
        "reject_if_rejected_exists": True,
        "reject_if_prep_dir_exists": True,
        "prep_dir": "_prep",
        "reject_if_pending_review": True,
        "minimumdigits": 2,
        "extension_case": "preserve",
        "compute_full_sha256": False,
        "integrity_mode": "partial",
        "archive_timestamp_format": "%Y-%m-%d_%H%M%S",
        "archive_max_retries": 5,
    },
    "report": {
        "html_table_max_rows": 1000,
        "default_output_dir": "_prep/reports",
    },
    "metashape": {
        "headless_timeout_seconds": 600,
        "executable_path": None,
    },
    "logging": {
        "level": "INFO",
        "path": "%LOCALAPPDATA%/PhotogrammetryAnalyser/logs",
        "rotation_mb": 10,
        "keep_files": 5,
    },
}


def _freeze_defaults(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze_defaults(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_defaults(item) for item in value)
    return value


#: Configuration par défaut complète (lecture seule).
DEFAULTS: MappingProxyType[str, Any] = _freeze_defaults(_RAW_DEFAULTS)


def default_config() -> dict[str, Any]:
    """Retourne une copie profonde modifiable de la configuration par défaut."""
    return copy.deepcopy(_RAW_DEFAULTS)


__all__ = [
    "CONFIG_SCHEMA_VERSION",
    "DEFAULTS",
    "default_config",
]