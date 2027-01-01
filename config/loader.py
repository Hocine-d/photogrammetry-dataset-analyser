"""Chargement, fusion et validation de la configuration.

Le fichier ``config/settings.json`` est facultatif : en son absence, les valeurs
par défaut de ``config/defaults.py`` sont utilisées. Les clés fournies par
l'utilisateur remplacent les valeurs par défaut (fusion profonde pour les
mappings, remplacement intégral pour les autres valeurs, dont les listes).
"""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import tempfile
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from config.defaults import CONFIG_SCHEMA_VERSION, DEFAULTS, default_config
from core.durable_io import fsync_directory
from core.exceptions import ConfigError
from core.immutable import deep_freeze, to_plain

LOGGER = logging.getLogger(__name__)

#: Nom par défaut du fichier de réglages, situé dans le dossier ``config/``.
SETTINGS_FILENAME = "settings.json"

_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
_READ_CHECK_MODES = frozenset({"auto", "full", "header"})
_EXIFTOOL_READ_TRANSPORTS = frozenset({"stay_open", "batch"})
_INTEGRITY_MODES = frozenset({"partial", "full"})
_FORBIDDEN_NAME_CHARS = frozenset('<>:"|?*')
_WINDOWS_RESERVED_STEMS = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def settings_path() -> Path:
    """Chemin du fichier de réglages ``settings.json`` dans le dossier ``config/``."""
    return Path(__file__).resolve().parent / SETTINGS_FILENAME


def _clone_value(value: Any, _seen: set[int] | None = None) -> Any:
    """Copie profonde compatible avec ``MappingProxyType``."""
    if isinstance(value, (Mapping, list, tuple, set)):
        seen = set() if _seen is None else _seen
        obj_id = id(value)
        if obj_id in seen:
            raise ConfigError("Référence circulaire détectée dans la configuration.")
        seen.add(obj_id)
        try:
            if isinstance(value, Mapping):
                return {key: _clone_value(item, seen) for key, item in value.items()}
            if isinstance(value, list):
                return [_clone_value(item, seen) for item in value]
            if isinstance(value, tuple):
                return tuple(_clone_value(item, seen) for item in value)
            return {_clone_value(item, seen) for item in value}
        finally:
            seen.remove(obj_id)
    return copy.deepcopy(value)


def _deep_merge_into(target: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    for key, value in override.items():
        if key in target and isinstance(target[key], dict) and isinstance(value, Mapping):
            _deep_merge_into(target[key], value)
        else:
            target[key] = _clone_value(value)
    return target


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """Fusionne ``override`` dans ``base`` (profond pour les mappings).

    La fusion est récursive uniquement lorsque la valeur dans ``base`` et celle
    dans ``override`` sont des ``Mapping`` ; toute autre valeur (dont les listes)
    remplace intégralement celle de ``base``. ``base`` et ``override`` ne sont
    pas modifiés : une nouvelle structure mutable est retournée (compatible
    avec les structures gelées via ``MappingProxyType``).
    """
    if not isinstance(base, Mapping) or not isinstance(override, Mapping):
        raise TypeError("deep_merge attend deux mappings.")
    result = _clone_value(base)
    return _deep_merge_into(result, override)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Constante JSON non autorisée : {token!r}.")


def _check_schema_version(value: Any, *, source_label: str = "") -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value != CONFIG_SCHEMA_VERSION:
        prefix = f"schema_version invalide dans {source_label}" if source_label else "schema_version invalide"
        raise ConfigError(
            f"{prefix} : attendu {CONFIG_SCHEMA_VERSION}, lu {value!r}."
        )


def load_config(path: Path | None = None) -> Mapping[str, Any]:
    """Charge la configuration effective.

    Si ``path`` (par défaut ``config/settings.json``) existe, lit le JSON en
    UTF-8 (tolère un éventuel BOM UTF-8 en lecture, sans constantes non
    standard ``NaN``/``Infinity``), vérifie qu'il s'agit d'un objet doté du
    bon ``schema_version`` et le fusionne sur les défauts ; si le fichier est
    absent (hors lien symbolique cassé), utilise directement les valeurs par
    défaut. Valide ensuite la configuration et retourne une structure gelée en
    profondeur.

    Lève :class:`ConfigError` en cas d'erreur d'E/S, de lien symbolique cassé,
    d'encodage UTF-8 invalide, de JSON invalide ou d'échec de validation.
    """
    file_path = Path(path) if path is not None else settings_path()
    effective = default_config()
    raw_text: str | None
    try:
        raw_text = file_path.read_text(encoding="utf-8-sig")
    except FileNotFoundError as exc:
        if file_path.is_symlink():
            raise ConfigError(f"Impossible de lire la configuration {file_path} : {exc}") from exc
        raw_text = None
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"Impossible de lire la configuration {file_path} : {exc}") from exc

    if raw_text is not None:
        try:
            raw = json.loads(raw_text, parse_constant=_reject_json_constant)
        except ValueError as exc:
            raise ConfigError(f"Impossible de lire la configuration {file_path} : {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"La configuration {file_path} doit être un objet JSON.")
        _check_schema_version(raw.get("schema_version"), source_label=str(file_path))
        effective = deep_merge(effective, raw)

    validate_config(effective)
    _normalize_effective_config(effective)
    LOGGER.info("Configuration chargée (fichier=%s)", file_path)
    return deep_freeze(effective)


def save_config(
    config: Mapping[str, Any],
    path: Path | None = None,
    *,
    validate: bool = True,
) -> None:
    """Écrit ``config`` dans ``path`` (par défaut ``config/settings.json``).

    Écrit atomiquement du JSON encodé en UTF-8 sans BOM et force
    ``schema_version`` à ``CONFIG_SCHEMA_VERSION``. Lorsque ``validate`` vaut
    ``True`` (défaut), valide la configuration via :func:`validate_config`
    avant l'écriture. Lève :class:`ConfigError` en cas d'échec de validation,
    de structure non sérialisable ou d'erreur d'E/S.
    """
    if not isinstance(config, Mapping):
        raise ConfigError("La configuration à enregistrer doit être un mapping.")

    file_path = Path(path) if path is not None else settings_path()
    payload = to_plain(config)
    if not isinstance(payload, dict):
        raise ConfigError("La configuration à enregistrer doit être un mapping.")
    payload["schema_version"] = CONFIG_SCHEMA_VERSION
    if validate:
        validate_config(payload)

    try:
        serialized = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Impossible de sérialiser la configuration {file_path} : {exc}") from exc

    tmp_path: Path | None = None
    fd: int | None = None
    try:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        fd, raw_tmp = tempfile.mkstemp(
            dir=file_path.parent,
            prefix=f".{file_path.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(raw_tmp)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            fd = None
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, file_path)
        fsync_directory(file_path.parent)
    except OSError as exc:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise ConfigError(f"Impossible d'écrire la configuration {file_path} : {exc}") from exc


def _is_finite_number(value: Any) -> bool:
    """Vrai pour un nombre fini ; les entiers n'ont pas besoin de conversion."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    return isinstance(value, int) or math.isfinite(value)


def _check_positive_number(
    mapping: Mapping[str, Any], section: str, key: str, *, strict: bool = False
) -> None:
    value = mapping.get(key)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ConfigError(f"Configuration invalide : {section}.{key} doit être numérique, lu : {value!r}.")
    if not _is_finite_number(value):
        raise ConfigError(f"Configuration invalide : {section}.{key} doit être fini, lu : {value!r}.")
    if strict and value <= 0:
        raise ConfigError(
            f"Configuration invalide : {section}.{key} doit être strictement positif, lu : {value!r}."
        )
    if not strict and value < 0:
        raise ConfigError(
            f"Configuration invalide : {section}.{key} doit être positif ou nul, lu : {value!r}."
        )


def _check_positive_int(mapping: Mapping[str, Any], section: str, key: str) -> None:
    value = mapping.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ConfigError(
            f"Configuration invalide : {section}.{key} doit être un entier positif, lu : {value!r}."
        )


def _check_optional_positive_int(mapping: Mapping[str, Any], section: str, key: str) -> None:
    value = mapping.get(key)
    if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value <= 0):
        raise ConfigError(
            f"Configuration invalide : {section}.{key} doit être un entier positif ou null, "
            f"lu : {value!r}."
        )


def _check_bool(mapping: Mapping[str, Any], section: str, key: str) -> None:
    value = mapping.get(key)
    if not isinstance(value, bool):
        raise ConfigError(f"Configuration invalide : {section}.{key} doit être un booléen, lu : {value!r}.")


def _check_str(mapping: Mapping[str, Any], section: str, key: str) -> None:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(
            f"Configuration invalide : {section}.{key} doit être une chaîne non vide, lu : {value!r}."
        )


def _check_enum_str(
    mapping: Mapping[str, Any],
    section: str,
    key: str,
    allowed: frozenset[str] | set[str],
) -> None:
    value = mapping.get(key)
    if not isinstance(value, str) or value not in allowed:
        raise ConfigError(
            f"Configuration invalide : {section}.{key} doit valoir une valeur parmi "
            f"{sorted(allowed)}, lu : {value!r}."
        )


def _has_forbidden_segment_chars(segment: str) -> bool:
    return any(
        ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_NAME_CHARS
        for ch in segment
    )


def _is_windows_reserved_name(segment: str) -> bool:
    stem = segment.split(".", 1)[0].rstrip().upper()
    return stem in _WINDOWS_RESERVED_STEMS


def _check_relative_subpath(mapping: Mapping[str, Any], section: str, key: str) -> tuple[str, ...]:
    _check_str(mapping, section, key)
    raw = str(mapping[key])
    if raw != raw.strip():
        raise ConfigError(
            f"Configuration invalide : {section}.{key} ne doit pas contenir d'espaces "
            f"en début ou fin de chaîne, lu : {raw!r}."
        )
    if (
        Path(raw).is_absolute()
        or PurePosixPath(raw).is_absolute()
        or PureWindowsPath(raw).is_absolute()
        or PureWindowsPath(raw).drive
    ):
        raise ConfigError(f"Configuration invalide : {section}.{key} doit être un chemin relatif, lu : {raw!r}.")
    cleaned = raw.rstrip("/\\")
    if not cleaned:
        raise ConfigError(f"Configuration invalide : {section}.{key} doit être un chemin relatif valide, lu : {raw!r}.")
    parts = cleaned.replace("\\", "/").split("/")
    for part in parts:
        if (
            part in ("", ".", "..")
            or part != part.strip()
            or part.endswith((" ", "."))
            or _is_windows_reserved_name(part)
            or _has_forbidden_segment_chars(part)
        ):
            raise ConfigError(
                f"Configuration invalide : {section}.{key} contient un segment invalide, lu : {raw!r}."
            )
    return tuple(part.casefold() for part in parts)


def _is_same_or_nested(parent: tuple[str, ...], child: tuple[str, ...]) -> bool:
    return parent == child or (len(parent) < len(child) and child[: len(parent)] == parent)


def _check_archive_timestamp_format(mapping: Mapping[str, Any], section: str, key: str) -> None:
    _check_str(mapping, section, key)
    fmt = str(mapping[key])
    try:
        rendered = datetime(2026, 1, 2, 3, 4, 5).strftime(fmt)
    except ValueError as exc:
        raise ConfigError(
            f"Configuration invalide : {section}.{key} est un format strftime invalide : {exc}"
        ) from exc
    if (
        not rendered
        or rendered != rendered.strip()
        or rendered in (".", "..")
        or rendered.endswith((" ", "."))
        or _is_windows_reserved_name(rendered)
        or "/" in rendered
        or "\\" in rendered
        or _has_forbidden_segment_chars(rendered)
    ):
        raise ConfigError(
            f"Configuration invalide : {section}.{key} produit un nom de dossier invalide, lu : {fmt!r}."
        )


def _check_extensions(mapping: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = mapping.get(key)
    if not isinstance(value, (list, tuple)) or not value:
        raise ConfigError(f"Configuration invalide : scan.{key} doit être une liste non vide.")
    normalized: list[str] = []
    seen: set[str] = set()
    for ext in value:
        if (
            not isinstance(ext, str)
            or len(ext) < 2
            or not ext.startswith(".")
            or ext.endswith(".")
            or ".." in ext
            or "/" in ext
            or "\\" in ext
            or any(ch.isspace() for ch in ext)
            or _has_forbidden_segment_chars(ext)
        ):
            raise ConfigError(
                f"Configuration invalide : scan.{key} doit contenir des extensions "
                f"au format '.ext', lu : {ext!r}."
            )
        lowered = ext.casefold()
        if lowered in seen:
            raise ConfigError(
                f"Configuration invalide : extension dupliquée dans scan.{key} : {ext!r}."
            )
        seen.add(lowered)
        normalized.append(lowered)
    return tuple(normalized)


def _get_section(config: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    if name not in config:
        raise ConfigError(f"Configuration invalide : section {name!r} manquante.")
    section = config[name]
    if not isinstance(section, Mapping):
        raise ConfigError(
            f"Configuration invalide : la section {name!r} doit être un mapping, "
            f"lu : {type(section).__name__}."
        )
    return section


def _warn_unknown_keys(config: Mapping[str, Any]) -> None:
    for key in config:
        if key not in DEFAULTS:
            LOGGER.warning("Clé de configuration inconnue conservée : %r", key)
    for section_name, default_section in DEFAULTS.items():
        if not isinstance(default_section, Mapping):
            continue
        section = config.get(section_name)
        if isinstance(section, Mapping):
            for key in section:
                if key not in default_section:
                    LOGGER.warning(
                        "Clé de configuration inconnue conservée dans %s : %r",
                        section_name,
                        key,
                    )


def _validate_scan(scan: Mapping[str, Any]) -> None:
    _check_bool(scan, "scan", "follow_symlinks")
    pixel_exts = _check_extensions(scan, "pixel_extensions")
    meta_exts = _check_extensions(scan, "metadata_only_extensions")
    overlap = sorted(set(pixel_exts) & set(meta_exts))
    if overlap:
        raise ConfigError(
            "Configuration invalide : extensions présentes à la fois dans "
            f"scan.pixel_extensions et scan.metadata_only_extensions : {overlap}."
        )


def _validate_analysis(analysis: Mapping[str, Any]) -> None:
    _check_positive_number(analysis, "analysis", "aperture_warning_from", strict=True)
    _check_positive_int(analysis, "analysis", "high_iso_warning_from")
    _check_positive_number(analysis, "analysis", "burst_interval_seconds", strict=True)
    _check_positive_int(analysis, "analysis", "burst_min_length")
    if analysis["burst_min_length"] < 2:
        raise ConfigError("Configuration invalide : analysis.burst_min_length doit valoir au moins 2.")
    _check_optional_positive_int(analysis, "analysis", "max_image_pixels")
    _check_positive_int(analysis, "analysis", "max_decode_memory_mb")
    _check_bool(analysis, "analysis", "detect_exact_duplicates")
    _check_positive_number(analysis, "analysis", "focal_group_rounding_mm", strict=True)
    _check_positive_number(analysis, "analysis", "slow_shutter_min_s", strict=True)
    _check_positive_number(analysis, "analysis", "slow_shutter_factor", strict=True)
    _check_positive_int(analysis, "analysis", "slow_shutter_min_sample")
    _check_positive_int(analysis, "analysis", "regularity_run_min_length")
    if analysis["regularity_run_min_length"] < 2:
        raise ConfigError("Configuration invalide : analysis.regularity_run_min_length doit valoir au moins 2.")
    _check_positive_number(analysis, "analysis", "regularity_tolerance_ratio", strict=True)
    _check_positive_number(analysis, "analysis", "regularity_break_factor", strict=True)
    coverage = analysis.get("regularity_significant_coverage")
    if (
        not isinstance(coverage, (int, float))
        or isinstance(coverage, bool)
        or not _is_finite_number(coverage)
        or not 0 < coverage <= 1
    ):
        raise ConfigError(
            "Configuration invalide : analysis.regularity_significant_coverage doit être "
            f"dans ]0 ; 1], lu : {coverage!r}."
        )
    _check_enum_str(analysis, "analysis", "read_check_mode", _READ_CHECK_MODES)
    _check_optional_positive_int(analysis, "analysis", "max_workers")
    _check_optional_positive_int(analysis, "analysis", "io_workers")


def _validate_exiftool(exiftool: Mapping[str, Any]) -> None:
    _check_positive_int(exiftool, "exiftool", "batch_size")
    _check_positive_number(exiftool, "exiftool", "timeout_seconds", strict=True)
    _check_positive_number(exiftool, "exiftool", "write_timeout_seconds", strict=True)
    _check_enum_str(exiftool, "exiftool", "read_transport", _EXIFTOOL_READ_TRANSPORTS)
    _check_optional_positive_int(exiftool, "exiftool", "read_workers")
    _check_optional_positive_int(exiftool, "exiftool", "write_workers")
    _check_positive_int(exiftool, "exiftool", "read_chunk_size")
    if exiftool["read_chunk_size"] > 2000:
        raise ConfigError(
            "Configuration invalide : exiftool.read_chunk_size ne doit pas dépasser 2000, "
            f"lu : {exiftool['read_chunk_size']!r}."
        )
    _check_positive_number(exiftool, "exiftool", "stay_open_timeout_seconds", strict=True)


def _validate_preparation(preparation: Mapping[str, Any]) -> None:
    rejected_parts = _check_relative_subpath(preparation, "preparation", "move_rejected_to")
    unreadable_parts = _check_relative_subpath(preparation, "preparation", "move_unreadable_to")
    prep_parts = _check_relative_subpath(preparation, "preparation", "prep_dir")
    if rejected_parts == unreadable_parts or _is_same_or_nested(unreadable_parts, rejected_parts):
        raise ConfigError(
            "Configuration invalide : preparation.move_rejected_to et "
            "preparation.move_unreadable_to entrent en collision."
        )
    if _is_same_or_nested(prep_parts, rejected_parts) or _is_same_or_nested(rejected_parts, prep_parts):
        raise ConfigError(
            "Configuration invalide : preparation.prep_dir et "
            "preparation.move_rejected_to doivent être disjoints."
        )
    if _is_same_or_nested(prep_parts, unreadable_parts) or _is_same_or_nested(unreadable_parts, prep_parts):
        raise ConfigError(
            "Configuration invalide : preparation.prep_dir et "
            "preparation.move_unreadable_to doivent être disjoints."
        )

    _check_bool(preparation, "preparation", "reject_if_rejected_exists")
    _check_bool(preparation, "preparation", "reject_if_prep_dir_exists")
    _check_bool(preparation, "preparation", "reject_if_pending_review")
    _check_positive_int(preparation, "preparation", "minimumdigits")
    if preparation.get("extension_case") != "preserve":
        raise ConfigError(
            "Configuration invalide : preparation.extension_case doit valoir 'preserve' en V1, "
            f"lu : {preparation.get('extension_case')!r}."
        )
    _check_bool(preparation, "preparation", "compute_full_sha256")
    _check_enum_str(preparation, "preparation", "integrity_mode", _INTEGRITY_MODES)
    _check_archive_timestamp_format(preparation, "preparation", "archive_timestamp_format")
    _check_positive_int(preparation, "preparation", "archive_max_retries")


def _validate_report(report: Mapping[str, Any]) -> None:
    _check_positive_int(report, "report", "html_table_max_rows")
    _check_str(report, "report", "default_output_dir")


def _validate_metashape(metashape: Mapping[str, Any]) -> None:
    _check_positive_number(metashape, "metashape", "headless_timeout_seconds", strict=True)
    exe = metashape.get("executable_path")
    if exe is not None and (not isinstance(exe, str) or not exe.strip()):
        raise ConfigError(
            f"Configuration invalide : metashape.executable_path doit être une chaîne non vide ou null, lu : {exe!r}."
        )


def _validate_logging(logging_cfg: Mapping[str, Any]) -> None:
    _check_enum_str(logging_cfg, "logging", "level", _LOG_LEVELS)
    _check_str(logging_cfg, "logging", "path")
    _check_positive_int(logging_cfg, "logging", "rotation_mb")
    keep = logging_cfg.get("keep_files")
    if not isinstance(keep, int) or isinstance(keep, bool) or keep < 0:
        raise ConfigError(f"Configuration invalide : logging.keep_files doit être un entier >= 0, lu : {keep!r}.")


def _normalize_effective_config(config: dict[str, Any]) -> None:
    """Ramène une rotation de journaux nulle à un fichier de sauvegarde."""
    logging_cfg = config.get("logging")
    if isinstance(logging_cfg, dict) and logging_cfg.get("keep_files") == 0:
        LOGGER.warning(
            "Configuration : logging.keep_files = 0 remplacé par 1 pour conserver "
            "la rotation des journaux."
        )
        logging_cfg["keep_files"] = 1


def validate_config(config: Mapping[str, Any]) -> None:
    """Valide la configuration effective ; lève :class:`ConfigError` en cas d'erreur.

    Les clés inconnues (de premier niveau ou à l'intérieur des sections)
    produisent un avertissement dans le journal sans bloquer le chargement et
    sont conservées. Chaque section attendue doit être présente et être un
    mapping.
    """
    if not isinstance(config, Mapping):
        raise ConfigError("La configuration doit être un mapping.")
    _check_schema_version(config.get("schema_version"))
    _warn_unknown_keys(config)

    _validate_scan(_get_section(config, "scan"))
    _validate_analysis(_get_section(config, "analysis"))
    _validate_exiftool(_get_section(config, "exiftool"))
    _validate_preparation(_get_section(config, "preparation"))
    _validate_report(_get_section(config, "report"))
    _validate_metashape(_get_section(config, "metashape"))
    _validate_logging(_get_section(config, "logging"))


def analysis_config_view(
    config: Mapping[str, Any],
    *,
    require_sections: bool = False,
) -> Mapping[str, Any]:
    """Vue gelée des sections ``scan`` et ``analysis``."""
    if not isinstance(config, Mapping):
        raise ConfigError("La configuration doit être un mapping.")
    view: dict[str, Any] = {}
    for name in ("scan", "analysis"):
        if name not in config:
            if require_sections:
                raise ConfigError(f"Configuration invalide : section {name!r} manquante.")
            view[name] = {}
            continue
        section = config[name]
        if not isinstance(section, Mapping):
            raise ConfigError(
                f"Configuration invalide : la section {name!r} doit être un mapping, "
                f"lu : {type(section).__name__}."
            )
        view[name] = _clone_value(section)
    return deep_freeze(view)


__all__ = [
    "SETTINGS_FILENAME",
    "analysis_config_view",
    "deep_merge",
    "load_config",
    "save_config",
    "settings_path",
    "validate_config",
]