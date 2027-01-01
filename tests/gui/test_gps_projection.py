"""Tests unitaires de gui/gps_projection.py (projection ENU, trajectoire et formatage)."""

from __future__ import annotations

import ast
import math
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from types import MappingProxyType

import pytest

from core.models import GpsData, GpsState, Orientation, PhotoRecord, ReadResult
from gui import gps_projection
from gui.gps_projection import (
    filter_projection,
    format_distance_fr,
    nice_metric_step,
    project_photos,
)


class _NoOffsetTz(tzinfo):
    """Fuseau factice retournant utcoffset() = None (naïf selon Python)."""

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return None


def _photo(
    relative_path: str,
    *,
    gps: GpsData | None = None,
    gps_state: GpsState | None = None,
    datetime_original: datetime | None = None,
    subsec: str | None = None,
) -> PhotoRecord:
    """Construit un PhotoRecord minimal et valide pour les tests de projection."""
    effective_state = (
        gps_state
        if gps_state is not None
        else (GpsState.OK if gps is not None else GpsState.ABSENT)
    )
    return PhotoRecord(
        relative_path=relative_path,
        filename=Path(relative_path).name,
        extension=".jpg",
        size_bytes=1024,
        mtime=0.0,
        mtime_ns=0,
        format="JPEG",
        width_raw=4000,
        height_raw=3000,
        width_effective=4000,
        height_effective=3000,
        orientation=Orientation.LANDSCAPE,
        read_result=ReadResult.OK,
        read_error=None,
        datetime_original=datetime_original,
        subsec=subsec,
        gps=gps,
        gps_state=effective_state,
    )


# ------------------------------------------------------------------ Architecture
def test_gps_projection_is_pure_without_qt_gui_or_io_imports() -> None:
    """Le module de calcul pur ne doit importer ni Qt, ni gui.*, ni I/O."""
    assert gps_projection.__file__ is not None
    source_path = Path(gps_projection.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    forbidden_prefixes = (
        "PySide6",
        "PyQt",
        "qtpy",
        "gui",
        "os",
        "pathlib",
        "shutil",
        "socket",
        "subprocess",
        "urllib",
        "requests",
    )
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "Import relatif interdit dans gps_projection.py"
            if node.module:
                imported.append(node.module)
    forbidden = [name for name in imported if name.startswith(forbidden_prefixes)]
    assert not forbidden, f"Imports interdits détectés : {forbidden}"


# ------------------------------------------------------------------ Cas vides & invalides
def test_project_empty_sequence() -> None:
    res = project_photos(())
    assert not res.has_points
    assert res.origin is None
    assert res.points == ()
    assert isinstance(res.points_by_path, MappingProxyType)
    assert len(res.points_by_path) == 0
    assert res.track_segments == ()
    assert res.total_photos == 0
    assert res.plotted_count == 0
    assert res.missing_gps_count == 0
    assert res.incomplete_gps_count == 0
    assert res.invalid_gps_count == 0
    assert res.outlier_count == 0
    assert res.min_altitude_m is None
    assert res.max_altitude_m is None
    assert res.cluster_span_east_m == 0.0
    assert res.cluster_span_north_m == 0.0


def test_project_counts_missing_incomplete_and_invalid_gps() -> None:
    photos = [
        _photo("a_absent.jpg", gps=None, gps_state=GpsState.ABSENT),
        _photo("b_ok_without_data.jpg", gps=None, gps_state=GpsState.OK),
        _photo("c_incomplete.jpg", gps=None, gps_state=GpsState.INCOMPLETE),
        _photo("d_lat_nan.jpg", gps=GpsData(float("nan"), 2.35)),
        _photo("e_lon_nan.jpg", gps=GpsData(48.85, float("nan"))),
        _photo("f_lat_ninf.jpg", gps=GpsData(float("-inf"), 2.35)),
        _photo("g_lon_inf.jpg", gps=GpsData(48.85, float("inf"))),
        _photo("h_lat_high.jpg", gps=GpsData(90.1, 2.35)),
        _photo("i_lat_low.jpg", gps=GpsData(-90.1, 2.35)),
        _photo("j_lon_low.jpg", gps=GpsData(48.85, -180.1)),
        _photo("k_lon_high.jpg", gps=GpsData(48.85, 180.1)),
    ]
    res = project_photos(photos)
    assert not res.has_points
    assert res.origin is None
    assert res.total_photos == 11
    assert res.plotted_count == 0
    assert res.missing_gps_count == 2
    assert res.incomplete_gps_count == 1
    assert res.invalid_gps_count == 8


def test_exact_valid_lat_lon_bounds_are_accepted() -> None:
    photos = [
        _photo("south_pole.jpg", gps=GpsData(-90.0, -180.0)),
        _photo("north_pole.jpg", gps=GpsData(90.0, 180.0)),
    ]
    res = project_photos(photos)
    assert res.plotted_count == 2
    assert res.invalid_gps_count == 0
    assert all(
        math.isfinite(pt.east_m) and math.isfinite(pt.north_m) for pt in res.points
    )


def test_points_are_sorted_deterministically_immutable_and_do_not_mutate_input() -> None:
    photos = [
        _photo("z_last.jpg", gps=GpsData(48.8566, 2.3522)),
        _photo("a_first.jpg", gps=GpsData(48.8567, 2.3523)),
    ]
    res = project_photos(photos)
    assert [pt.relative_path for pt in res.points] == ["a_first.jpg", "z_last.jpg"]
    assert [p.relative_path for p in photos] == ["z_last.jpg", "a_first.jpg"]
    assert res.origin is not None

    with pytest.raises(FrozenInstanceError):
        res.origin.latitude = 0.0  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        res.points[0].east_m = 1.0  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        res.plotted_count = 99  # type: ignore[misc]
    with pytest.raises(TypeError):
        res.points_by_path["autre.jpg"] = res.points[0]  # type: ignore[index]


# ------------------------------------------------------------------ Projection ENU WGS84
def test_single_point_centers_at_zero_with_zero_span() -> None:
    res = project_photos([_photo("only.jpg", gps=GpsData(45.7640, 4.8357, 180.0))])
    assert res.has_points
    assert res.origin is not None
    assert res.origin.latitude == pytest.approx(45.7640)
    assert res.origin.longitude == pytest.approx(4.8357)
    pt = res.points_by_path["only.jpg"]
    assert pt.east_m == pytest.approx(0.0, abs=1e-6)
    assert pt.north_m == pytest.approx(0.0, abs=1e-6)
    assert pt.altitude_m == pytest.approx(180.0)
    assert not pt.is_outlier
    assert res.cluster_span_east_m == 0.0
    assert res.cluster_span_north_m == 0.0
    assert res.min_altitude_m == pytest.approx(180.0)
    assert res.max_altitude_m == pytest.approx(180.0)


def test_enu_cardinal_directions_and_latitude_cos_scaling() -> None:
    lat0, lon0 = 48.8566, 2.3522
    delta = 0.001
    # Trois points en L : la médiane tombe exactement sur (lat0, lon0).
    photos = [
        _photo("origin.jpg", gps=GpsData(lat0, lon0)),
        _photo("north.jpg", gps=GpsData(lat0 + delta, lon0)),
        _photo("east.jpg", gps=GpsData(lat0, lon0 + delta)),
    ]
    res = project_photos(photos)
    p0 = res.points_by_path["origin.jpg"]
    pn = res.points_by_path["north.jpg"]
    pe = res.points_by_path["east.jpg"]

    assert p0.east_m == pytest.approx(0.0, abs=1e-6)
    assert p0.north_m == pytest.approx(0.0, abs=1e-6)

    # +0,001° Nord à 48,85°N ≈ 111,2 m ; Est ≈ 0
    assert pn.east_m == pytest.approx(0.0, abs=0.05)
    assert 110.5 < pn.north_m < 112.0

    # +0,001° Est à 48,85°N ≈ 111,3 * cos(48,85°) ≈ 73,4 m ; Nord ≈ 0
    assert pe.north_m == pytest.approx(0.0, abs=0.05)
    assert 72.0 < pe.east_m < 75.0
    assert (pe.east_m / pn.north_m) == pytest.approx(
        math.cos(math.radians(lat0)), rel=0.015
    )


def test_enu_south_west_signs_and_southern_hemisphere() -> None:
    lat0, lon0 = -33.8688, 151.2093
    delta = 0.001
    photos = [
        _photo("origin.jpg", gps=GpsData(lat0, lon0)),
        _photo("north.jpg", gps=GpsData(lat0 + delta, lon0)),
        _photo("south.jpg", gps=GpsData(lat0 - delta, lon0)),
        _photo("east.jpg", gps=GpsData(lat0, lon0 + delta)),
        _photo("west.jpg", gps=GpsData(lat0, lon0 - delta)),
    ]
    res = project_photos(photos)
    pn = res.points_by_path["north.jpg"]
    ps = res.points_by_path["south.jpg"]
    pe = res.points_by_path["east.jpg"]
    pw = res.points_by_path["west.jpg"]

    assert pn.north_m > 110.0
    assert ps.north_m < -110.0
    assert ps.north_m == pytest.approx(-pn.north_m, abs=0.05)
    assert abs(pn.east_m) < 0.05
    assert abs(ps.east_m) < 0.05

    assert pe.east_m > 90.0
    assert pw.east_m < -90.0
    assert pw.east_m == pytest.approx(-pe.east_m, abs=0.05)
    assert abs(pe.north_m) < 0.05
    assert abs(pw.north_m) < 0.05


def test_antimeridian_continuity() -> None:
    photos = [
        _photo("west.jpg", gps=GpsData(10.0, 179.998)),
        _photo("center.jpg", gps=GpsData(10.0, 179.999)),
        _photo("east.jpg", gps=GpsData(10.0, -179.999)),
    ]
    res = project_photos(photos)
    assert res.outlier_count == 0
    pw = res.points_by_path["west.jpg"]
    pc = res.points_by_path["center.jpg"]
    pe = res.points_by_path["east.jpg"]
    assert pw.east_m < pc.east_m < pe.east_m
    assert res.cluster_span_east_m < 400.0
    assert res.cluster_span_north_m < 5.0


def test_antipodal_longitudes_origin_fallback() -> None:
    # Vecteur circulaire moyen quasi nul → repli sur la première longitude (0.0).
    res = project_photos(
        [
            _photo("a.jpg", gps=GpsData(0.0, 0.0)),
            _photo("b.jpg", gps=GpsData(0.0, 180.0)),
        ]
    )
    assert res.plotted_count == 2
    assert res.origin is not None
    assert res.origin.latitude == pytest.approx(0.0)
    assert res.origin.longitude == pytest.approx(-90.0)
    assert all(
        math.isfinite(pt.east_m) and math.isfinite(pt.north_m) for pt in res.points
    )


def test_horizontal_projection_ignores_missing_or_non_finite_altitudes() -> None:
    photos = [
        _photo("no_alt.jpg", gps=GpsData(48.85, 2.35, None)),
        _photo("nan_alt.jpg", gps=GpsData(48.85, 2.35, float("nan"))),
        _photo("inf_alt.jpg", gps=GpsData(48.85, 2.35, float("inf"))),
        _photo("ninf_alt.jpg", gps=GpsData(48.85, 2.35, float("-inf"))),
        _photo("neg_alt.jpg", gps=GpsData(48.85, 2.35, -12.5)),
        _photo("high_alt.jpg", gps=GpsData(48.85, 2.35, 500.0)),
    ]
    res = project_photos(photos)
    for pt in res.points:
        assert pt.east_m == pytest.approx(0.0, abs=1e-6)
        assert pt.north_m == pytest.approx(0.0, abs=1e-6)
    assert res.points_by_path["no_alt.jpg"].altitude_m is None
    assert res.points_by_path["nan_alt.jpg"].altitude_m is None
    assert res.points_by_path["inf_alt.jpg"].altitude_m is None
    assert res.points_by_path["ninf_alt.jpg"].altitude_m is None
    assert res.points_by_path["neg_alt.jpg"].altitude_m == pytest.approx(-12.5)
    assert res.points_by_path["high_alt.jpg"].altitude_m == pytest.approx(500.0)
    assert res.min_altitude_m == pytest.approx(-12.5)
    assert res.max_altitude_m == pytest.approx(500.0)


# ------------------------------------------------------------------ Détection d'outliers
def test_null_island_outlier_isolated_from_cluster_bounds() -> None:
    photos = [
        _photo("p1.jpg", gps=GpsData(48.8566, 2.3522)),
        _photo("p2.jpg", gps=GpsData(48.8570, 2.3526)),
        _photo("p3.jpg", gps=GpsData(48.8568, 2.3524)),
        _photo("p4.jpg", gps=GpsData(48.8569, 2.3525)),
        _photo("glitch.jpg", gps=GpsData(0.0, 0.0)),
    ]
    res = project_photos(photos)
    assert res.outlier_count == 1
    assert res.points_by_path["glitch.jpg"].is_outlier is True
    for name in ("p1.jpg", "p2.jpg", "p3.jpg", "p4.jpg"):
        assert res.points_by_path[name].is_outlier is False
    assert res.cluster_span_east_m < 100.0
    assert res.cluster_span_north_m < 100.0
    assert (res.max_east_m - res.min_east_m) > 100_000.0


def test_null_island_detected_even_with_two_photos() -> None:
    res = project_photos(
        [
            _photo("paris.jpg", gps=GpsData(48.8566, 2.3522)),
            _photo("null_island.jpg", gps=GpsData(0.0, 0.0)),
        ]
    )
    assert res.outlier_count == 1
    assert res.points_by_path["null_island.jpg"].is_outlier is True
    assert res.points_by_path["paris.jpg"].is_outlier is False
    assert res.cluster_span_east_m == 0.0
    assert res.cluster_span_north_m == 0.0


def test_all_points_at_null_island_are_not_flagged_as_outliers() -> None:
    res = project_photos(
        [
            _photo("a.jpg", gps=GpsData(0.0, 0.0)),
            _photo("b.jpg", gps=GpsData(0.0, 0.0)),
        ]
    )
    assert res.outlier_count == 0
    assert all(not pt.is_outlier for pt in res.points)


def test_outlier_edge_cases_two_distant_points_and_near_null_island() -> None:
    # Avec n == 2 hors Null Island, far_threshold = inf : aucun point aberrant.
    two_distant = project_photos(
        [
            _photo("paris.jpg", gps=GpsData(48.8566, 2.3522)),
            _photo("lyon.jpg", gps=GpsData(45.7640, 4.8357)),
        ]
    )
    assert two_distant.outlier_count == 0

    # Null Island à <= 1 000 m de l'origine (~278 m) : non flagué.
    near_zero = project_photos(
        [
            _photo("zero.jpg", gps=GpsData(0.0, 0.0)),
            _photo("nearby.jpg", gps=GpsData(0.005, 0.0)),
        ]
    )
    assert near_zero.outlier_count == 0


def test_distant_non_zero_outlier_and_normal_corridor_no_false_positive() -> None:
    # 1) Point erroné à ~80 km d'un chantier dense
    distant_res = project_photos(
        [
            _photo("c1.jpg", gps=GpsData(45.7640, 4.8357)),
            _photo("c2.jpg", gps=GpsData(45.7642, 4.8359)),
            _photo("c3.jpg", gps=GpsData(45.7641, 4.8358)),
            _photo("c4.jpg", gps=GpsData(45.7643, 4.8360)),
            _photo("far.jpg", gps=GpsData(46.5000, 4.8357)),
        ]
    )
    assert distant_res.outlier_count == 1
    assert distant_res.points_by_path["far.jpg"].is_outlier is True

    # 2) Corridor drone légitime de ~5 km : aucun faux positif
    corridor = [
        _photo(f"line_{i}.jpg", gps=GpsData(45.7640 + i * 0.01, 4.8357))
        for i in range(5)
    ]
    corridor_res = project_photos(corridor)
    assert corridor_res.outlier_count == 0


# ------------------------------------------------------------------ Trajectoire & dates
def test_track_segments_order_subsec_tiebreak_and_gap_split() -> None:
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    photos = [
        _photo("p_50.jpg", gps=GpsData(45.0, 4.0), datetime_original=t0, subsec="50"),
        _photo("p_05.jpg", gps=GpsData(45.0001, 4.0), datetime_original=t0, subsec="05"),
        _photo(
            "p_long.jpg",
            gps=GpsData(45.00015, 4.0),
            datetime_original=t0,
            subsec="123456789",
        ),
        _photo(
            "p_mix.jpg",
            gps=GpsData(45.00012, 4.0),
            datetime_original=t0,
            subsec="1a2b3",
        ),
        _photo("p_2.jpg", gps=GpsData(45.0002, 4.0), datetime_original=t0, subsec="2"),
        # Photo isolée > 900 s après t0 et > 900 s avant la session 2 : ignorée comme segment
        _photo(
            "isolated.jpg",
            gps=GpsData(45.0003, 4.0),
            datetime_original=t0 + timedelta(minutes=30),
        ),
        # Deuxième session
        _photo(
            "s2_b.jpg",
            gps=GpsData(45.0004, 4.0),
            datetime_original=t0 + timedelta(minutes=60, seconds=5),
            subsec="abc",
        ),
        _photo(
            "s2_a.jpg",
            gps=GpsData(45.0005, 4.0),
            datetime_original=t0 + timedelta(minutes=60, seconds=5),
            subsec="",
        ),
        # Photo sans date et photo sans GPS : exclues des segments
        _photo("undated.jpg", gps=GpsData(45.0006, 4.0), datetime_original=None),
        _photo("no_gps.jpg", gps=None, datetime_original=t0 + timedelta(seconds=1)),
    ]
    res = project_photos(photos, session_gap_s=900.0)
    assert res.track_segments == (
        ("p_05.jpg", "p_mix.jpg", "p_long.jpg", "p_2.jpg", "p_50.jpg"),
        ("s2_a.jpg", "s2_b.jpg"),
    )


def test_track_segments_separate_naive_and_offset_aware_datetimes() -> None:
    naive_t = datetime(2026, 6, 1, 10, 0, 0)
    utc_t = datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC)
    plus2_t = datetime(2026, 6, 1, 12, 0, 10, tzinfo=timezone(timedelta(hours=2)))
    photos = [
        _photo(
            "naive_2.jpg",
            gps=GpsData(45.0, 4.0),
            datetime_original=naive_t + timedelta(seconds=5),
        ),
        _photo("naive_1.jpg", gps=GpsData(45.0001, 4.0), datetime_original=naive_t),
        # 12:00:10+02:00 == 10:00:10 UTC → doit suivre 10:00:00 UTC
        _photo("aware_2.jpg", gps=GpsData(45.0002, 4.0), datetime_original=plus2_t),
        _photo("aware_1.jpg", gps=GpsData(45.0003, 4.0), datetime_original=utc_t),
    ]
    res = project_photos(photos)
    assert res.track_segments == (
        ("aware_1.jpg", "aware_2.jpg"),
        ("naive_1.jpg", "naive_2.jpg"),
    )


def test_track_segments_custom_tzinfo_naive_singletons_and_exact_gap_boundary() -> None:
    # Une photo naïve + une photo offset-aware isolées ne forment pas un segment.
    singletons = project_photos(
        [
            _photo("naive.jpg", gps=GpsData(45.0, 4.0), datetime_original=datetime(2026, 6, 1, 10, 0, 0)),
            _photo(
                "aware.jpg",
                gps=GpsData(45.0001, 4.0),
                datetime_original=datetime(2026, 6, 1, 10, 0, 2, tzinfo=UTC),
            ),
        ]
    )
    assert singletons.track_segments == ()

    # tzinfo avec utcoffset()=None est classé comme naïf et regroupé avec tzinfo=None.
    custom_naive = project_photos(
        [
            _photo(
                "n1.jpg",
                gps=GpsData(45.0, 4.0),
                datetime_original=datetime(2026, 6, 1, 12, 0, 0, tzinfo=_NoOffsetTz()),
            ),
            _photo(
                "n2.jpg",
                gps=GpsData(45.0001, 4.0),
                datetime_original=datetime(2026, 6, 1, 12, 0, 5),
            ),
        ]
    )
    assert custom_naive.track_segments == (("n1.jpg", "n2.jpg"),)

    # Borne exacte : delta == session_gap_s ne coupe pas le segment.
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    boundary = project_photos(
        [
            _photo("g1.jpg", gps=GpsData(45.0, 4.0), datetime_original=t0),
            _photo(
                "g2.jpg",
                gps=GpsData(45.0001, 4.0),
                datetime_original=t0 + timedelta(seconds=10),
            ),
            _photo(
                "g3.jpg",
                gps=GpsData(45.0002, 4.0),
                datetime_original=t0 + timedelta(seconds=21),
            ),
            _photo(
                "g4.jpg",
                gps=GpsData(45.0003, 4.0),
                datetime_original=t0 + timedelta(seconds=25),
            ),
        ],
        session_gap_s=10.0,
    )
    assert boundary.track_segments == (("g1.jpg", "g2.jpg"), ("g3.jpg", "g4.jpg"))


# ------------------------------------------------------------------ Filtrage à origine fixe
def test_filter_projection_preserves_origin_and_reuses_points() -> None:
    t0 = datetime(2026, 6, 1, 9, 0, 0)
    all_photos = [
        _photo("p1.jpg", gps=GpsData(48.8566, 2.3522, 100.0), datetime_original=t0),
        _photo(
            "p2.jpg",
            gps=GpsData(48.8576, 2.3522, 120.0),
            datetime_original=t0 + timedelta(seconds=10),
        ),
        _photo(
            "p3.jpg",
            gps=GpsData(48.8566, 2.3532, 140.0),
            datetime_original=t0 + timedelta(seconds=20),
        ),
        _photo("p4_no_gps.jpg", gps=None),
    ]
    base = project_photos(all_photos)
    subset = [all_photos[1], all_photos[2], all_photos[3]]
    filtered = filter_projection(base, subset)

    assert filtered.origin == base.origin
    assert filtered.total_photos == 3
    assert filtered.plotted_count == 2
    assert filtered.missing_gps_count == 1
    assert filtered.points_by_path["p2.jpg"] is base.points_by_path["p2.jpg"]
    assert filtered.points_by_path["p3.jpg"] is base.points_by_path["p3.jpg"]
    assert filtered.min_altitude_m == pytest.approx(120.0)
    assert filtered.max_altitude_m == pytest.approx(140.0)
    assert filtered.track_segments == (("p2.jpg", "p3.jpg"),)

    # session_gap_s personnalisé propagé par filter_projection
    split_filtered = filter_projection(base, subset, session_gap_s=5.0)
    assert split_filtered.track_segments == ()


def test_adaptive_session_gaps_per_base_and_anchored_on_filter() -> None:
    naive_t = datetime(2026, 6, 1, 8, 0, 0)
    aware_t = datetime(2026, 6, 1, 8, 0, 0, tzinfo=UTC)
    # Base naïve : 4 écarts de 20 min (médiane haute 1200 s -> seuil 4800 s = 80 min),
    # dont une photo sans GPS qui participe malgré tout au seuil global du dossier.
    # Un écart final de 60 min (3600 s <= 4800 s) reste donc relié.
    naive_photos = [
        _photo("n0.jpg", gps=GpsData(45.000, 4.0), datetime_original=naive_t),
        _photo("n1.jpg", gps=None, datetime_original=naive_t + timedelta(minutes=20)),
        _photo("n2.jpg", gps=GpsData(45.001, 4.0), datetime_original=naive_t + timedelta(minutes=40)),
        _photo("n3.jpg", gps=GpsData(45.002, 4.0), datetime_original=naive_t + timedelta(minutes=60)),
        _photo("n4.jpg", gps=GpsData(45.003, 4.0), datetime_original=naive_t + timedelta(minutes=80)),
        _photo("n5.jpg", gps=GpsData(45.004, 4.0), datetime_original=naive_t + timedelta(minutes=140)),
    ]
    # Base offset-aware : écarts de 1 min -> seuil plancher 1800 s (30 min).
    # Un écart final de 40 min (2400 s > 1800 s) coupe donc le segment.
    aware_photos = [
        _photo("a0.jpg", gps=GpsData(45.010, 4.0), datetime_original=aware_t),
        _photo("a1.jpg", gps=GpsData(45.011, 4.0), datetime_original=aware_t + timedelta(minutes=1)),
        _photo("a2.jpg", gps=GpsData(45.012, 4.0), datetime_original=aware_t + timedelta(minutes=2)),
        _photo("a3.jpg", gps=GpsData(45.013, 4.0), datetime_original=aware_t + timedelta(minutes=3)),
        _photo("a4.jpg", gps=GpsData(45.014, 4.0), datetime_original=aware_t + timedelta(minutes=43)),
        _photo("a5.jpg", gps=GpsData(45.015, 4.0), datetime_original=aware_t + timedelta(minutes=44)),
    ]
    base = project_photos([*naive_photos, *aware_photos])
    assert isinstance(base.session_gaps_by_base, MappingProxyType)
    assert dict(base.session_gaps_by_base) == {
        "naive": 4800.0,
        "offset-aware": 1800.0,
    }
    assert base.track_segments == (
        ("a0.jpg", "a1.jpg", "a2.jpg", "a3.jpg"),
        ("a4.jpg", "a5.jpg"),
        ("n0.jpg", "n2.jpg", "n3.jpg", "n4.jpg", "n5.jpg"),
    )

    # Le filtrage ne recalcule pas le seuil : n4-n5 (60 min) reste relié grâce au seuil 80 min ancré.
    filtered = filter_projection(base, [naive_photos[4], naive_photos[5]])
    assert dict(filtered.session_gaps_by_base) == {
        "naive": 4800.0,
        "offset-aware": 1800.0,
    }
    assert filtered.track_segments == (("n4.jpg", "n5.jpg"),)


def test_filter_projection_empty_subset_and_outlier_removal() -> None:
    cluster = [
        _photo("c1.jpg", gps=GpsData(48.8566, 2.3522)),
        _photo("c2.jpg", gps=GpsData(48.8568, 2.3524)),
        _photo("c3.jpg", gps=GpsData(48.8567, 2.3523)),
        _photo("c4.jpg", gps=GpsData(48.8569, 2.3525)),
    ]
    glitch = _photo("glitch.jpg", gps=GpsData(0.0, 0.0))
    base = project_photos([*cluster, glitch])
    assert base.outlier_count == 1

    # Filtrage total : l'origine reste ancrée.
    empty = filter_projection(base, ())
    assert empty.origin == base.origin
    assert not empty.has_points
    assert empty.total_photos == 0
    assert empty.plotted_count == 0
    assert empty.outlier_count == 0
    assert empty.track_segments == ()

    # Retrait de l'outlier : les bornes du cluster coïncident avec min/max.
    without_outlier = filter_projection(base, cluster)
    assert without_outlier.origin == base.origin
    assert without_outlier.outlier_count == 0
    assert without_outlier.cluster_min_east_m == without_outlier.min_east_m
    assert without_outlier.cluster_max_east_m == without_outlier.max_east_m
    assert without_outlier.cluster_min_north_m == without_outlier.min_north_m
    assert without_outlier.cluster_max_north_m == without_outlier.max_north_m

    # Conservation de l'outlier : son drapeau issu de base est préservé.
    with_outlier = filter_projection(base, [cluster[0], glitch])
    assert with_outlier.origin == base.origin
    assert with_outlier.outlier_count == 1
    assert with_outlier.points_by_path["glitch.jpg"].is_outlier is True
    assert with_outlier.cluster_span_east_m == 0.0


def test_filter_projection_handles_empty_base_and_new_photos() -> None:
    empty_base = project_photos(())
    extra = _photo("extra.jpg", gps=GpsData(48.85, 2.35, 50.0))
    from_empty = filter_projection(empty_base, [extra])
    assert from_empty.plotted_count == 1
    assert from_empty.origin is not None

    base = project_photos([_photo("base.jpg", gps=GpsData(48.85, 2.35))])
    mixed = filter_projection(
        base,
        [
            _photo("added_ok.jpg", gps=GpsData(48.851, 2.35)),
            _photo("added_null.jpg", gps=GpsData(0.0, 0.0)),
            _photo("added_bad.jpg", gps=GpsData(95.0, 2.35)),
            _photo("added_inc.jpg", gps=None, gps_state=GpsState.INCOMPLETE),
            _photo("added_none.jpg", gps=None),
        ],
    )
    assert mixed.origin == base.origin
    assert mixed.plotted_count == 2
    assert mixed.invalid_gps_count == 1
    assert mixed.incomplete_gps_count == 1
    assert mixed.missing_gps_count == 1
    assert mixed.points_by_path["added_ok.jpg"].north_m > 100.0
    # Contrat actuel : filter_projection ne réévalue pas is_outlier hors base.
    assert mixed.points_by_path["added_ok.jpg"].is_outlier is False
    assert mixed.points_by_path["added_null.jpg"].is_outlier is False


# ------------------------------------------------------------------ Utilitaires métriques
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (-5.0, 1.0),
        (0.0, 1.0),
        (float("nan"), 1.0),
        (float("inf"), 1.0),
        (float("-inf"), 1.0),
        (0.12, 0.1),
        (0.30, 0.2),
        (0.60, 0.5),
        (1.4, 1.0),
        (1.5, 1.0),
        (3.1, 2.0),
        (3.5, 2.0),
        (7.2, 5.0),
        (7.5, 5.0),
        (9.0, 10.0),
        (42.0, 50.0),
    ],
)
def test_nice_metric_step(raw: float, expected: float) -> None:
    assert nice_metric_step(raw) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("meters", "expected"),
    [
        (float("nan"), "—"),
        (float("inf"), "—"),
        (float("-inf"), "—"),
        (0.0, "0\u00a0m"),
        (-0.01, "0\u00a0m"),
        (-50.5, "-50,5\u00a0m"),
        (0.5, "0,5\u00a0m"),
        (1.0, "1\u00a0m"),
        (10.0, "10\u00a0m"),
        (10.4, "10,4\u00a0m"),
        (84.2, "84,2\u00a0m"),
        (100.0, "100\u00a0m"),
        (250.4, "250\u00a0m"),
        (1000.0, "1\u00a0km"),
        (1500.0, "1,5\u00a0km"),
        (-1500.0, "-1,5\u00a0km"),
        (12500.0, "12,5\u00a0km"),
        (125400.0, "125\u00a0km"),
    ],
)
def test_format_distance_fr(meters: float, expected: str) -> None:
    assert format_distance_fr(meters) == expected