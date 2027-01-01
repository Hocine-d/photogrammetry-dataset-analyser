"""Pré-calcul hors thread UI des données dérivées d'un rapport (module pur sans Qt).

Construit en fin d'analyse (dans le worker) les groupes du tableau de bord, la
projection GPS de base et l'index des constats, puis les expose via un cache
faible-référencé par rapport afin d'éviter ces calculs sur le thread principal.
Les consommateurs replient sur leur calcul habituel si le cache est absent.
"""

from __future__ import annotations

import threading
import weakref
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from core.models import DatasetReport
from gui.gps_projection import GpsProjectionResult, project_photos
from rules.profile import (
    DEFAULT_FOCAL_ROUNDING_MM,
    ProfileGroup,
    build_groups,
)


@dataclass(frozen=True, slots=True)
class ReportPrecompute:
    """Résultats pré-calculés immuables associés à un rapport."""

    groups_all: Mapping[str, tuple[ProfileGroup, ...]]
    base_projection: GpsProjectionResult
    photo_count: int


_CACHE_LOCK = threading.Lock()
_PRECOMPUTE_CACHE: dict[
    int, tuple[weakref.ref[DatasetReport], ReportPrecompute]
] = {}


def compute_precompute(report: DatasetReport) -> ReportPrecompute:
    """Construit le pré-calcul de ``report`` (caches inclus), le met en cache et le retourne.

    Ne conserve aucune référence forte à ``report`` : l'entrée est purgée
    automatiquement par une ``weakref`` lorsque le rapport est libéré, et toute
    réutilisation vérifie l'identité exacte de l'objet.
    """
    report.warm_caches()
    rounding = report.analysis_config.get("analysis", {}).get(
        "focal_group_rounding_mm", DEFAULT_FOCAL_ROUNDING_MM
    )
    precompute = ReportPrecompute(
        groups_all=MappingProxyType(build_groups(report.photos, rounding)),
        base_projection=project_photos(report.photos),
        photo_count=len(report.photos),
    )
    key = id(report)

    def _evict(
        dead_ref: weakref.ref[DatasetReport],
        _cache: dict[
            int, tuple[weakref.ref[DatasetReport], ReportPrecompute]
        ] = _PRECOMPUTE_CACHE,
        _key: int = key,
    ) -> None:
        with _CACHE_LOCK:
            existing = _cache.get(_key)
            if existing is not None and existing[0] is dead_ref:
                del _cache[_key]

    ref = weakref.ref(report, _evict)
    with _CACHE_LOCK:
        _PRECOMPUTE_CACHE[key] = (ref, precompute)
    return precompute


def get_precompute(report: DatasetReport) -> ReportPrecompute | None:
    """Retourne le pré-calcul mis en cache pour ce ``report`` exact, sinon ``None``."""
    key = id(report)
    with _CACHE_LOCK:
        entry = _PRECOMPUTE_CACHE.get(key)
        if entry is not None and entry[0]() is report:
            return entry[1]
    return None


def clear_precompute_cache() -> None:
    """Vide le cache des pré-calculs (notamment pour l'isolation des tests)."""
    with _CACHE_LOCK:
        _PRECOMPUTE_CACHE.clear()
