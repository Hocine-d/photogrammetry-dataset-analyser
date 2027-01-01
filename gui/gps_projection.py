"""Projection métrique relative et trajectoire GPS (module pur sans import Qt).

Convertit les coordonnées géodésiques WGS84 (``PhotoRecord.gps``) en
coordonnées planes locales Est/Nord (en mètres) dans le repère ENU centré sur
la médiane du nuage de points. Respecte les invariants du cœur :

- aucune mutation ni lecture disque ;
- aucune invention de coordonnées ou de fuseau horaire ;
- séparation stricte entre dates naïves et dates ``offset-aware``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType

from core.models import GpsData, GpsState, PhotoRecord, is_naive_datetime
from core.time_range import SESSION_MIN_GAP_SECONDS, adaptive_session_gaps_by_base

# Paramètres de l'ellipsoïde WGS84 (mètres)
_WGS84_A = 6_378_137.0
_WGS84_F = 1.0 / 298.257223563
_WGS84_E2 = _WGS84_F * (2.0 - _WGS84_F)


def _default_session_gaps() -> Mapping[str, float]:
    return MappingProxyType(
        {
            "naive": SESSION_MIN_GAP_SECONDS,
            "offset-aware": SESSION_MIN_GAP_SECONDS,
        }
    )


def _resolve_session_gaps(
    photos: Sequence[PhotoRecord],
    session_gap_s: float | None,
    *,
    fallback: Mapping[str, float] | None = None,
) -> Mapping[str, float]:
    if session_gap_s is not None:
        gap = float(session_gap_s)
        return MappingProxyType({"naive": gap, "offset-aware": gap})
    if fallback is not None:
        return MappingProxyType(dict(fallback))
    return adaptive_session_gaps_by_base(photos)


@dataclass(frozen=True, slots=True)
class OriginReference:
    """Origine géodésique du repère local (0 m, 0 m)."""

    latitude: float
    longitude: float


@dataclass(frozen=True, slots=True)
class ProjectedPoint:
    """Position métrique relative d'une photographie géolocalisée."""

    relative_path: str
    filename: str
    latitude: float
    longitude: float
    altitude_m: float | None
    east_m: float
    north_m: float
    is_outlier: bool = False


@dataclass(frozen=True, slots=True)
class GpsProjectionResult:
    """Résultat complet de projection d'un ensemble de photographies."""

    origin: OriginReference | None
    points: tuple[ProjectedPoint, ...]
    points_by_path: Mapping[str, ProjectedPoint]
    track_segments: tuple[tuple[str, ...], ...]
    total_photos: int
    plotted_count: int
    missing_gps_count: int
    incomplete_gps_count: int
    invalid_gps_count: int
    outlier_count: int
    min_east_m: float
    max_east_m: float
    min_north_m: float
    max_north_m: float
    cluster_min_east_m: float
    cluster_max_east_m: float
    cluster_min_north_m: float
    cluster_max_north_m: float
    min_altitude_m: float | None
    max_altitude_m: float | None
    session_gaps_by_base: Mapping[str, float] = field(
        default_factory=_default_session_gaps
    )

    @property
    def has_points(self) -> bool:
        return self.plotted_count > 0

    @property
    def cluster_span_east_m(self) -> float:
        return max(0.0, self.cluster_max_east_m - self.cluster_min_east_m)

    @property
    def cluster_span_north_m(self) -> float:
        return max(0.0, self.cluster_max_north_m - self.cluster_min_north_m)


def _refine_datetime(dt: datetime, subsec: str | None) -> datetime:
    """Injecte ``SubSecTimeOriginal`` dans les microsecondes sans inventer de fuseau."""
    if not subsec:
        return dt
    digits = "".join(ch for ch in subsec if ch.isdigit())
    if not digits:
        return dt
    microsecond = int(digits[:6].ljust(6, "0"))
    return dt.replace(microsecond=microsecond)


def is_valid_lat_lon(lat: float, lon: float) -> bool:
    return (
        math.isfinite(lat)
        and math.isfinite(lon)
        and -90.0 <= lat <= 90.0
        and -180.0 <= lon <= 180.0
    )


def _finite_altitude(altitude_m: float | None) -> float | None:
    if altitude_m is None or not math.isfinite(altitude_m):
        return None
    return altitude_m


def _wrap_lon_deg(delta_lon: float) -> float:
    return ((delta_lon + 180.0) % 360.0) - 180.0


def _median(sorted_values: Sequence[float]) -> float:
    n = len(sorted_values)
    if n == 0:
        raise ValueError("Impossible de calculer la médiane d'une séquence vide.")
    mid = n // 2
    if n % 2 == 1:
        return sorted_values[mid]
    return 0.5 * (sorted_values[mid - 1] + sorted_values[mid])


def _compute_median_origin(coords: Sequence[tuple[float, float]]) -> OriginReference:
    """Origine médiane robuste, y compris à travers l'antiméridien (±180°)."""
    lats = sorted(lat for lat, _ in coords)
    sum_cos = sum(math.cos(math.radians(lon)) for _, lon in coords)
    sum_sin = sum(math.sin(math.radians(lon)) for _, lon in coords)
    if math.hypot(sum_cos, sum_sin) > 1e-9:
        lon_ref = math.degrees(math.atan2(sum_sin, sum_cos))
    else:
        lon_ref = coords[0][1]
    lon_offsets = sorted(_wrap_lon_deg(lon - lon_ref) for _, lon in coords)
    origin_lat = _median(lats)
    origin_lon = _wrap_lon_deg(lon_ref + _median(lon_offsets))
    return OriginReference(latitude=origin_lat, longitude=origin_lon)


def _geodetic_to_ecef(lat_deg: float, lon_deg: float) -> tuple[float, float, float]:
    """Convertit (lat, lon, h=0) WGS84 vers ECEF en mètres."""
    phi = math.radians(lat_deg)
    lam = math.radians(lon_deg)
    sin_phi = math.sin(phi)
    cos_phi = math.cos(phi)
    n_curv = _WGS84_A / math.sqrt(1.0 - _WGS84_E2 * sin_phi * sin_phi)
    x = n_curv * cos_phi * math.cos(lam)
    y = n_curv * cos_phi * math.sin(lam)
    z = n_curv * (1.0 - _WGS84_E2) * sin_phi
    return x, y, z


def _ecef_delta_to_enu(
    dx: float,
    dy: float,
    dz: float,
    origin_lat_deg: float,
    origin_lon_deg: float,
) -> tuple[float, float]:
    """Projette un vecteur ECEF sur le plan tangent local (Est, Nord) en mètres."""
    phi0 = math.radians(origin_lat_deg)
    lam0 = math.radians(origin_lon_deg)
    sin_phi0 = math.sin(phi0)
    cos_phi0 = math.cos(phi0)
    sin_lam0 = math.sin(lam0)
    cos_lam0 = math.cos(lam0)

    east = -sin_lam0 * dx + cos_lam0 * dy
    north = (
        -sin_phi0 * cos_lam0 * dx
        - sin_phi0 * sin_lam0 * dy
        + cos_phi0 * dz
    )
    return east, north


def _detect_outliers(
    coords_enu: Sequence[tuple[float, float, float, float]],
) -> tuple[bool, ...]:
    """Identifie les points géographiquement aberrants (ex. Null Island).

    ``coords_enu`` contient ``(lat, lon, east_m, north_m)``.
    """
    n = len(coords_enu)
    if n <= 1:
        return (False,) * n

    distances = [math.hypot(east, north) for _, _, east, north in coords_enu]
    if n >= 3:
        sorted_d = sorted(distances)
        d_med = _median(sorted_d)
        mad = _median(sorted(abs(d - d_med) for d in sorted_d))
        robust_sigma = 1.4826 * mad
        far_threshold = max(25_000.0, 10.0 * max(d_med + 3.0 * robust_sigma, 100.0))
    else:
        far_threshold = float("inf")

    flags: list[bool] = []
    for (lat, lon, _, _), dist in zip(coords_enu, distances, strict=True):
        is_null_island = abs(lat) < 1e-6 and abs(lon) < 1e-6 and dist > 1_000.0
        is_far_outlier = dist > far_threshold
        flags.append(is_null_island or is_far_outlier)
    return tuple(flags)


def _build_track_segments(
    photos: Sequence[PhotoRecord],
    plotted_paths: frozenset[str],
    *,
    session_gaps_by_base: Mapping[str, float],
) -> tuple[tuple[str, ...], ...]:
    """Construit des polylignes chronologiques par base temporelle compatible."""
    naive_entries: list[tuple[datetime, str]] = []
    aware_entries: list[tuple[datetime, str]] = []

    for photo in photos:
        if photo.relative_path not in plotted_paths or photo.datetime_original is None:
            continue
        refined = _refine_datetime(photo.datetime_original, photo.subsec)
        target = naive_entries if is_naive_datetime(refined) else aware_entries
        target.append((refined, photo.relative_path))

    segments: list[tuple[str, ...]] = []
    for base_name, group in (
        ("offset-aware", aware_entries),
        ("naive", naive_entries),
    ):
        if len(group) < 2:
            continue
        session_gap_s = session_gaps_by_base.get(base_name, SESSION_MIN_GAP_SECONDS)
        group.sort(key=lambda item: (item[0], item[1]))
        current: list[str] = [group[0][1]]
        prev_dt = group[0][0]
        for dt, rel_path in group[1:]:
            delta = (dt - prev_dt).total_seconds()
            if delta > session_gap_s:
                if len(current) >= 2:
                    segments.append(tuple(current))
                current = [rel_path]
            else:
                current.append(rel_path)
            prev_dt = dt
        if len(current) >= 2:
            segments.append(tuple(current))
    return tuple(segments)


def _summarize_projection(
    *,
    origin: OriginReference | None,
    projected: Sequence[ProjectedPoint],
    valid_photos: Sequence[PhotoRecord],
    total_photos: int,
    missing_count: int,
    incomplete_count: int,
    invalid_count: int,
    session_gaps_by_base: Mapping[str, float],
) -> GpsProjectionResult:
    points_tuple = tuple(sorted(projected, key=lambda pt: pt.relative_path))
    if not points_tuple:
        return GpsProjectionResult(
            origin=origin,
            points=(),
            points_by_path=MappingProxyType({}),
            track_segments=(),
            total_photos=total_photos,
            plotted_count=0,
            missing_gps_count=missing_count,
            incomplete_gps_count=incomplete_count,
            invalid_gps_count=invalid_count,
            outlier_count=0,
            min_east_m=0.0,
            max_east_m=0.0,
            min_north_m=0.0,
            max_north_m=0.0,
            cluster_min_east_m=0.0,
            cluster_max_east_m=0.0,
            cluster_min_north_m=0.0,
            cluster_max_north_m=0.0,
            min_altitude_m=None,
            max_altitude_m=None,
            session_gaps_by_base=session_gaps_by_base,
        )

    points_map = MappingProxyType({pt.relative_path: pt for pt in points_tuple})
    easts = [pt.east_m for pt in points_tuple]
    norths = [pt.north_m for pt in points_tuple]
    cluster_pts = [pt for pt in points_tuple if not pt.is_outlier]
    if not cluster_pts:
        cluster_pts = list(points_tuple)
    c_easts = [pt.east_m for pt in cluster_pts]
    c_norths = [pt.north_m for pt in cluster_pts]
    altitudes = [pt.altitude_m for pt in points_tuple if pt.altitude_m is not None]

    plotted_paths = frozenset(points_map.keys())
    tracks = _build_track_segments(
        valid_photos,
        plotted_paths,
        session_gaps_by_base=session_gaps_by_base,
    )

    return GpsProjectionResult(
        origin=origin,
        points=points_tuple,
        points_by_path=points_map,
        track_segments=tracks,
        total_photos=total_photos,
        plotted_count=len(points_tuple),
        missing_gps_count=missing_count,
        incomplete_gps_count=incomplete_count,
        invalid_gps_count=invalid_count,
        outlier_count=sum(1 for pt in points_tuple if pt.is_outlier),
        min_east_m=min(easts),
        max_east_m=max(easts),
        min_north_m=min(norths),
        max_north_m=max(norths),
        cluster_min_east_m=min(c_easts),
        cluster_max_east_m=max(c_easts),
        cluster_min_north_m=min(c_norths),
        cluster_max_north_m=max(c_norths),
        min_altitude_m=min(altitudes) if altitudes else None,
        max_altitude_m=max(altitudes) if altitudes else None,
        session_gaps_by_base=session_gaps_by_base,
    )


def project_photos(
    photos: Sequence[PhotoRecord],
    *,
    session_gap_s: float | None = None,
) -> GpsProjectionResult:
    """Projette toutes les photographies ayant des coordonnées GPS valides.

    Lorsque ``session_gap_s`` vaut ``None`` (défaut), le seuil de coupure des
    trajectoires est calculé par base temporelle sur l'ensemble de ``photos``
    via :func:`core.time_range.adaptive_session_gaps_by_base`
    (``max(30 min, 4 × médiane haute)``).
    """
    gaps_by_base = _resolve_session_gaps(photos, session_gap_s)
    missing_count = 0
    incomplete_count = 0
    invalid_count = 0
    valid_entries: list[tuple[PhotoRecord, GpsData]] = []

    for photo in sorted(photos, key=lambda p: p.relative_path):
        gps = photo.gps
        if photo.has_gps and gps is not None:
            if is_valid_lat_lon(gps.latitude, gps.longitude):
                valid_entries.append((photo, gps))
            else:
                invalid_count += 1
        elif photo.gps_state == GpsState.INCOMPLETE:
            incomplete_count += 1
        else:
            missing_count += 1

    if not valid_entries:
        return _summarize_projection(
            origin=None,
            projected=(),
            valid_photos=(),
            total_photos=len(photos),
            missing_count=missing_count,
            incomplete_count=incomplete_count,
            invalid_count=invalid_count,
            session_gaps_by_base=gaps_by_base,
        )

    origin = _compute_median_origin(
        [(gps.latitude, gps.longitude) for _, gps in valid_entries]
    )
    ox, oy, oz = _geodetic_to_ecef(origin.latitude, origin.longitude)

    coords_enu: list[tuple[float, float, float, float]] = []
    for _, gps in valid_entries:
        px, py, pz = _geodetic_to_ecef(gps.latitude, gps.longitude)
        east, north = _ecef_delta_to_enu(
            px - ox,
            py - oy,
            pz - oz,
            origin.latitude,
            origin.longitude,
        )
        coords_enu.append((gps.latitude, gps.longitude, east, north))

    outlier_flags = _detect_outliers(coords_enu)
    valid_photos: list[PhotoRecord] = []
    projected: list[ProjectedPoint] = []
    for (photo, gps), (lat, lon, east, north), is_outlier in zip(
        valid_entries, coords_enu, outlier_flags, strict=True
    ):
        valid_photos.append(photo)
        projected.append(
            ProjectedPoint(
                relative_path=photo.relative_path,
                filename=photo.filename,
                latitude=lat,
                longitude=lon,
                altitude_m=_finite_altitude(gps.altitude_m),
                east_m=east,
                north_m=north,
                is_outlier=is_outlier,
            )
        )

    return _summarize_projection(
        origin=origin,
        projected=projected,
        valid_photos=valid_photos,
        total_photos=len(photos),
        missing_count=missing_count,
        incomplete_count=incomplete_count,
        invalid_count=invalid_count,
        session_gaps_by_base=gaps_by_base,
    )


def filter_projection(
    base: GpsProjectionResult,
    photos: Sequence[PhotoRecord],
    *,
    session_gap_s: float | None = None,
) -> GpsProjectionResult:
    """Filtre une projection existante en conservant son origine et ses seuils de session."""
    if base.origin is None:
        return project_photos(photos, session_gap_s=session_gap_s)

    gaps_by_base = _resolve_session_gaps(
        photos, session_gap_s, fallback=base.session_gaps_by_base
    )
    missing_count = 0
    incomplete_count = 0
    invalid_count = 0
    valid_photos: list[PhotoRecord] = []
    projected: list[ProjectedPoint] = []
    origin_ecef: tuple[float, float, float] | None = None

    for photo in sorted(photos, key=lambda p: p.relative_path):
        existing = base.points_by_path.get(photo.relative_path)
        if existing is not None:
            valid_photos.append(photo)
            projected.append(existing)
            continue

        gps = photo.gps
        if photo.has_gps and gps is not None:
            if is_valid_lat_lon(gps.latitude, gps.longitude):
                if origin_ecef is None:
                    origin_ecef = _geodetic_to_ecef(
                        base.origin.latitude, base.origin.longitude
                    )
                ox, oy, oz = origin_ecef
                px, py, pz = _geodetic_to_ecef(gps.latitude, gps.longitude)
                east, north = _ecef_delta_to_enu(
                    px - ox,
                    py - oy,
                    pz - oz,
                    base.origin.latitude,
                    base.origin.longitude,
                )
                valid_photos.append(photo)
                projected.append(
                    ProjectedPoint(
                        relative_path=photo.relative_path,
                        filename=photo.filename,
                        latitude=gps.latitude,
                        longitude=gps.longitude,
                        altitude_m=_finite_altitude(gps.altitude_m),
                        east_m=east,
                        north_m=north,
                        is_outlier=False,
                    )
                )
            else:
                invalid_count += 1
        elif photo.gps_state == GpsState.INCOMPLETE:
            incomplete_count += 1
        else:
            missing_count += 1

    return _summarize_projection(
        origin=base.origin,
        projected=projected,
        valid_photos=valid_photos,
        total_photos=len(photos),
        missing_count=missing_count,
        incomplete_count=incomplete_count,
        invalid_count=invalid_count,
        session_gaps_by_base=gaps_by_base,
    )


def nice_metric_step(raw_step_m: float) -> float:
    """Arrondit un pas en mètres vers ``1, 2, 5 × 10ⁿ`` pour la grille et l'échelle."""
    if not math.isfinite(raw_step_m) or raw_step_m <= 0.0:
        return 1.0
    exp = math.floor(math.log10(raw_step_m))
    base = 10.0**exp
    frac = raw_step_m / base
    if frac <= 1.5:
        factor = 1.0
    elif frac <= 3.5:
        factor = 2.0
    elif frac <= 7.5:
        factor = 5.0
    else:
        factor = 10.0
    return factor * base


def format_distance_fr(meters: float) -> str:
    """Formate une distance métrique en français (sans troncature des zéros entiers)."""
    if not math.isfinite(meters):
        return "—"
    abs_m = abs(meters)
    if abs_m >= 1000.0:
        value = meters / 1000.0
        unit = "km"
    else:
        value = meters
        unit = "m"

    decimals = (
        0
        if abs(value) >= 100.0 or math.isclose(value, round(value), abs_tol=1e-6)
        else 1
    )
    formatted = f"{value:.{decimals}f}"
    if decimals > 0:
        formatted = formatted.rstrip("0").rstrip(".")
    formatted = formatted.replace(".", ",")
    if formatted == "-0":
        formatted = "0"
    return f"{formatted}\u00a0{unit}"