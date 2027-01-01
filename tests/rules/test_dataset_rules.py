"""Tests des règles de portée « dataset » et de leurs seuils (``rules/dataset_rules.py``)."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from config.defaults import default_config
from core.models import GpsState, ReadResult, Scope, Severity
from rules.base_rule import SWAP_ORIENTATION_TAGS
from rules.dataset_rules import (
    BurstSeriesRule,
    CameraSummaryRule,
    CaptureSpanRule,
    CloseCapturesRule,
    DimensionVariationRule,
    ExifAnalysisIncompleteRule,
    ExifCoverageRule,
    ExposureDistributionRule,
    FocalVariationRule,
    FormatMixRule,
    GpsCoverageRule,
    IgnoredFilesRule,
    MetadataOnlyFilesRule,
    MixedEquipmentRule,
    MixedOrientationRule,
    MultiCameraRule,
    MultiLensRule,
    TimeRegularityRule,
    WhiteBalanceVariationRule,
)
from tests.factories import (
    make_cohort,
    make_context,
    make_dated,
    make_exiftool_status,
    make_finding,
    make_gps,
    make_photo,
    make_stats,
)


def _config_with_analysis(**overrides: Any) -> dict[str, Any]:
    cfg = default_config()
    cfg["analysis"].update(overrides)
    return cfg


# ---------------------------------------------------------------------------
# MetadataOnlyFilesRule, ExifAnalysisIncompleteRule & IgnoredFilesRule
# ---------------------------------------------------------------------------


def test_metadata_only_files_rule() -> None:
    rule = MetadataOnlyFilesRule()
    assert rule.evaluate(make_context()) == ()

    # OK et UNREADABLE ne déclenchent pas metadata_only_files
    clean_ctx = make_context(
        photos=(
            make_photo("ok.jpg", read_result=ReadResult.OK),
            make_photo(
                "bad.jpg",
                read_result=ReadResult.UNREADABLE,
                width_raw=None,
                height_raw=None,
            ),
        )
    )
    assert rule.evaluate(clean_ctx) == ()

    ctx = make_context(
        photos=(
            make_photo("a.jpg", read_result=ReadResult.OK),
            make_photo("b.cr3", format="CR3", read_result=ReadResult.METADATA_ONLY),
            make_photo("c.xyz", format=None, read_result=ReadResult.UNSUPPORTED),
            make_photo("d.nef", format="NEF", read_result=ReadResult.METADATA_ONLY),
            make_photo("e.rw2", format="", read_result=ReadResult.METADATA_ONLY),
        )
    )
    findings = rule.evaluate(ctx)
    assert len(findings) == 1
    f = findings[0]
    assert f.rule_id == "metadata_only_files"
    assert f.scope == Scope.DATASET
    assert f.severity == Severity.ATTENTION
    assert isinstance(f.message, str) and f.message
    assert f.details["count"] == 4
    assert dict(f.details["formats"]) == {"CR3": 1, "NEF": 1, "inconnu": 2}
    assert dict(f.details["results"]) == {"metadata_only": 3, "unsupported": 1}
    assert dict(f.details["file_results"]) == {
        "b.cr3": "metadata_only",
        "c.xyz": "unsupported",
        "d.nef": "metadata_only",
        "e.rw2": "metadata_only",
    }
    assert set(f.affected_files) == {"b.cr3", "c.xyz", "d.nef", "e.rw2"}


def test_exif_analysis_incomplete_rule() -> None:
    rule = ExifAnalysisIncompleteRule()
    photos = (make_photo("a.jpg"), make_photo("b.jpg"))

    # Disponible et 0 lot en échec -> muet (même si affected_files non vide)
    ok_ctx = make_context(
        photos=photos,
        stats=make_stats(
            exiftool=make_exiftool_status(
                available=True,
                failed_batches=0,
                affected_files=("ignored.jpg",),
            )
        ),
    )
    assert rule.evaluate(ok_ctx) == ()

    # ExifTool indisponible (cause par défaut, puis cause personnalisée)
    unavail_stats = make_stats(
        exiftool=make_exiftool_status(available=False, failed_batches=0, cause=None)
    )
    f_unavail = rule.evaluate(make_context(photos=photos, stats=unavail_stats))
    assert len(f_unavail) == 1
    assert f_unavail[0].rule_id == "exif_analysis_incomplete"
    assert f_unavail[0].scope == Scope.DATASET
    assert f_unavail[0].severity == Severity.AVERTISSEMENT
    assert set(f_unavail[0].affected_files) == {"a.jpg", "b.jpg"}
    assert f_unavail[0].details["cause"] == "ExifTool absent ou non fonctionnel"
    assert f_unavail[0].details["affected"] == ("a.jpg", "b.jpg")

    custom_unavail = make_stats(
        exiftool=make_exiftool_status(available=False, cause="Exécutable introuvable")
    )
    f_custom = rule.evaluate(make_context(photos=photos, stats=custom_unavail))
    assert f_custom[0].details["cause"] == "Exécutable introuvable"

    # ExifTool disponible mais lots en échec : cause personnalisée puis cause par défaut
    partial_stats = make_stats(
        exiftool=make_exiftool_status(
            available=True,
            failed_batches=2,
            cause="timeout lot 2",
            affected_files=("b.jpg",),
        )
    )
    f_partial = rule.evaluate(make_context(photos=photos, stats=partial_stats))
    assert len(f_partial) == 1
    assert f_partial[0].details["failed_batches"] == 2
    assert f_partial[0].details["cause"] == "timeout lot 2"
    assert tuple(f_partial[0].affected_files) == ("b.jpg",)

    default_cause_stats = make_stats(
        exiftool=make_exiftool_status(
            available=True,
            failed_batches=1,
            cause=None,
            affected_files=("a.jpg",),
        )
    )
    f_default = rule.evaluate(make_context(photos=photos, stats=default_cause_stats))[0]
    assert f_default.details["cause"] == "au moins un lot en échec"


def test_exif_analysis_incomplete_rule_returns_empty_for_empty_dataset() -> None:
    rule = ExifAnalysisIncompleteRule()
    unavailable = make_stats(
        exiftool=make_exiftool_status(available=False, cause="Exécutable introuvable")
    )
    failed = make_stats(
        exiftool=make_exiftool_status(
            available=True,
            failed_batches=1,
            affected_files=("a.jpg",),
        )
    )

    assert rule.evaluate(make_context(photos=(), stats=unavailable)) == ()
    assert rule.evaluate(make_context(photos=(), stats=failed)) == ()


def test_ignored_files_rule_extracts_extensions_and_caps_details() -> None:
    rule = IgnoredFilesRule()
    assert rule.evaluate(make_context()) == ()

    many_ignored = tuple(f"extra_{i:03d}.tmp" for i in range(105, 0, -1)) + (
        "notes.txt",
        "dir/IMG.JPG",
        "dir\\archive.tar.gz",
        "sub.v1/noext",
        "README",
        ".gitignore",
        "trailingdot.",
    )
    stats = make_stats(ignored_files=many_ignored)
    findings = rule.evaluate(make_context(stats=stats))
    assert len(findings) == 1
    f = findings[0]
    assert f.rule_id == "ignored_files"
    assert f.scope == Scope.DATASET
    assert f.severity == Severity.INFORMATION
    assert f.affected_files == ()
    assert f.details["count"] == len(many_ignored)
    assert dict(f.details["extensions"]) == {
        "(sans extension)": 4,
        "gz": 1,
        "jpg": 1,
        "tmp": 105,
        "txt": 1,
    }
    assert len(f.details["files"]) == 100
    assert f.details["files"][0] == ".gitignore"
    assert f.details["files"] == tuple(sorted(many_ignored)[:100])


# ---------------------------------------------------------------------------
# ExifCoverageRule, FormatMixRule & GpsCoverageRule
# ---------------------------------------------------------------------------


def test_exif_coverage_rule_complete() -> None:
    rule = ExifCoverageRule()
    assert rule.evaluate(make_context()) == ()

    full_photo = make_photo(
        "full.jpg",
        camera_make="Sony",
        camera_model="A7R4",
        lens_model="FE 24mm",
        focal_length_mm=24.0,
        focal_length_35mm=24.0,
        aperture_f=8.0,
        iso=100,
        exposure_time_s=0.004,
        datetime_original=datetime(2026, 5, 1, 10, 0),
        white_balance="Auto",
        flash_fired=True,
        orientation_tag=1,
        gps=make_gps(),
    )
    f_ok = rule.evaluate(make_context(photos=(full_photo,)))
    assert len(f_ok) == 1
    assert f_ok[0].rule_id == "exif_coverage"
    assert f_ok[0].scope == Scope.DATASET
    assert f_ok[0].severity == Severity.INFORMATION
    assert f_ok[0].affected_files == ()
    assert dict(f_ok[0].details["missing_key_fields"]) == {}
    assert f_ok[0].details["total_photos"] == 1
    assert all(count == 1 for count in f_ok[0].details["presence"].values())


def test_exif_coverage_rule_missing_or_blank_key_fields() -> None:
    rule = ExifCoverageRule()
    dt = datetime(2026, 5, 1, 10, 0)
    complete = make_photo(
        "full.jpg",
        camera_make="Sony",
        camera_model="A7R4",
        focal_length_mm=24.0,
        datetime_original=dt,
        flash_fired=True,
        gps=make_gps(),
    )
    blank_make = make_photo(
        "blank_make.jpg",
        camera_make="   ",
        camera_model="A7R4",
        focal_length_mm=24.0,
        datetime_original=dt + timedelta(minutes=1),
        iso=400,
        flash_fired=False,
    )
    no_focal = make_photo(
        "no_focal.jpg",
        camera_make="Sony",
        camera_model="A7R4",
        focal_length_mm=None,
        datetime_original=dt + timedelta(minutes=2),
        lens_model="FE 24mm",
    )
    no_date = make_photo(
        "no_date.jpg",
        camera_make="Sony",
        camera_model="A7R4",
        focal_length_mm=24.0,
        datetime_original=None,
    )
    stats = make_stats(dates_missing_count=1, dates_unparseable_count=2)
    f_warn = rule.evaluate(
        make_context(photos=(complete, blank_make, no_focal, no_date), stats=stats)
    )
    assert len(f_warn) == 1
    f = f_warn[0]
    assert f.severity == Severity.ATTENTION
    assert set(f.affected_files) == {"blank_make.jpg", "no_focal.jpg", "no_date.jpg"}
    assert f.details["total_photos"] == 4
    assert dict(f.details["missing_key_fields"]) == {
        "blank_make.jpg": ("camera",),
        "no_focal.jpg": ("focal_length_mm",),
        "no_date.jpg": ("datetime_original",),
    }
    assert f.details["dates_missing_count"] == 1
    assert f.details["dates_unparseable_count"] == 2
    presence = f.details["presence"]
    assert presence["camera"] == 3
    assert presence["make"] == 3
    assert presence["model"] == 4
    assert presence["focal_length_mm"] == 3
    assert presence["datetime_original"] == 3
    assert presence["gps"] == 1
    assert presence["iso"] == 1
    assert presence["lens_model"] == 1
    assert presence["flash_fired"] == 2  # True et False comptent comme tag présent


def test_exif_coverage_rule_missing_key_fields_are_ordered_per_photo() -> None:
    rule = ExifCoverageRule()
    bare = make_photo(
        "bare.jpg",
        camera_make=None,
        camera_model=None,
        focal_length_mm=None,
        datetime_original=None,
    )
    finding = rule.evaluate(make_context(photos=(bare,)))[0]
    assert finding.affected_files == ("bare.jpg",)
    assert dict(finding.details["missing_key_fields"]) == {
        "bare.jpg": ("camera", "focal_length_mm", "datetime_original")
    }


def test_format_mix_rule() -> None:
    rule = FormatMixRule()
    assert rule.evaluate(make_context()) == ()

    # Un seul format réel (les format=None ou "" sont ignorés) -> muet
    single = make_context(
        photos=(
            make_photo("a.jpg", format="JPEG"),
            make_photo("b.jpg", format="JPEG"),
            make_photo("c.bin", format=""),
            make_photo(
                "bad.jpg",
                format=None,
                read_result=ReadResult.UNREADABLE,
                width_raw=None,
                height_raw=None,
            ),
        )
    )
    assert rule.evaluate(single) == ()

    mixed = make_context(
        photos=(
            make_photo("b.png", format="PNG", size_bytes=200),
            make_photo("a.jpg", format="JPEG", size_bytes=100),
            make_photo("c.jpg", format="JPEG", size_bytes=150),
            make_photo(
                "bad.jpg",
                format=None,
                size_bytes=999,
                read_result=ReadResult.UNREADABLE,
                width_raw=None,
                height_raw=None,
            ),
        )
    )
    findings = rule.evaluate(mixed)
    assert len(findings) == 1
    f = findings[0]
    assert f.rule_id == "format_mix"
    assert f.scope == Scope.DATASET
    assert f.severity == Severity.ATTENTION
    assert dict(f.details["formats"]) == {
        "JPEG": {"count": 2, "volume_bytes": 250},
        "PNG": {"count": 1, "volume_bytes": 200},
    }
    assert tuple(f.affected_files) == ("a.jpg", "b.png", "c.jpg")


def test_gps_coverage_rule_information_vs_mixed_attention() -> None:
    rule = GpsCoverageRule()
    assert rule.evaluate(make_context()) == ()

    # 100 % ABSENT -> INFORMATION, affected_files vide
    all_absent = make_context(photos=(make_photo("a.jpg"), make_photo("b.jpg")))
    f_abs = rule.evaluate(all_absent)[0]
    assert f_abs.severity == Severity.INFORMATION
    assert f_abs.affected_files == ()
    assert dict(f_abs.details) == {
        "usable": 0,
        "incomplete": 0,
        "absent": 2,
        "rate_percent": 0.0,
    }

    # 100 % OK -> INFORMATION
    all_ok = make_context(
        photos=(
            make_photo("a.jpg", gps=make_gps()),
            make_photo("b.jpg", gps=make_gps()),
        )
    )
    f_all = rule.evaluate(all_ok)[0]
    assert f_all.severity == Severity.INFORMATION
    assert f_all.details["rate_percent"] == 100.0
    assert set(f_all.affected_files) == {"a.jpg", "b.jpg"}

    # 0 % utilisable malgré un GPS incomplet -> INFORMATION, affected_files vide
    no_usable = make_context(
        photos=(
            make_photo("a.jpg", gps_state=GpsState.INCOMPLETE),
            make_photo("b.jpg", gps_state=GpsState.ABSENT),
        )
    )
    f_none = rule.evaluate(no_usable)[0]
    assert f_none.severity == Severity.INFORMATION
    assert dict(f_none.details) == {
        "usable": 0,
        "incomplete": 1,
        "absent": 1,
        "rate_percent": 0.0,
    }
    assert f_none.affected_files == ()

    # Dataset mixte (0 < usable < total) -> ATTENTION, inclut OK et INCOMPLETE
    mixed = make_context(
        photos=(
            make_photo("ok.jpg", gps=make_gps()),
            make_photo("inc.jpg", gps_state=GpsState.INCOMPLETE),
            make_photo("abs.jpg", gps_state=GpsState.ABSENT),
        )
    )
    f_mix = rule.evaluate(mixed)[0]
    assert f_mix.rule_id == "gps_coverage"
    assert f_mix.severity == Severity.ATTENTION
    assert set(f_mix.affected_files) == {"ok.jpg", "inc.jpg"}
    assert dict(f_mix.details) == {
        "usable": 1,
        "incomplete": 1,
        "absent": 1,
        "rate_percent": 33.3,
    }


# ---------------------------------------------------------------------------
# Équipement, focales, orientations, dimensions, exposition, balance des blancs
# ---------------------------------------------------------------------------


def test_camera_summary_rule() -> None:
    rule = CameraSummaryRule()
    assert rule.evaluate(make_context(photos=(make_photo("a.jpg"),))) == ()

    # Objectif seul sans appareil : se déclenche mais affected_files est vide
    lens_only = make_context(photos=(make_photo("a.jpg", lens_model="FE 24mm"),))
    f_lens_only = rule.evaluate(lens_only)
    assert len(f_lens_only) == 1
    assert f_lens_only[0].rule_id == "camera_summary"
    assert f_lens_only[0].severity == Severity.INFORMATION
    assert f_lens_only[0].affected_files == ()
    assert len(f_lens_only[0].details["cameras"]) == 0
    assert len(f_lens_only[0].details["lenses"]) == 1

    # Normalisation casse + espaces et tri de affected_files
    norm_ctx = make_context(
        photos=(
            make_photo("b.jpg", camera_make="Canon", camera_model="EOS R5", lens_model="RF 24mm"),
            make_photo("a.jpg", camera_make="canon", camera_model="eos r5 ", lens_model="RF 35mm"),
            make_photo("c.jpg"),
        )
    )
    f_norm = rule.evaluate(norm_ctx)[0]
    assert tuple(f_norm.affected_files) == ("a.jpg", "b.jpg")
    assert len(f_norm.details["cameras"]) == 1
    assert len(f_norm.details["lenses"]) == 2


def test_multi_camera_rule() -> None:
    rule = MultiCameraRule()
    assert rule.evaluate(make_context()) == ()

    uniform_ctx = make_context(
        photos=(
            make_photo("a.jpg", camera_make="Canon", camera_model="EOS R5"),
            make_photo("b.jpg", camera_make="canon", camera_model="eos r5 "),
            make_photo("c.jpg"),
        )
    )
    assert rule.evaluate(uniform_ctx) == ()

    multi_ctx = make_context(
        photos=(
            make_photo("b.jpg", camera_make="Sony", camera_model="A7R4"),
            make_photo("a.jpg", camera_make="Canon", camera_model="EOS R5"),
            make_photo("d.jpg", camera_make="Canon", camera_model="EOS R5"),
            make_photo("c.jpg"),
        )
    )
    findings = rule.evaluate(multi_ctx)
    assert len(findings) == 1
    f = findings[0]
    assert f.rule_id == "multi_camera"
    assert f.scope == Scope.DATASET
    assert f.severity == Severity.ATTENTION
    assert len(f.details["groups"]) == 2
    assert sorted(f.details["counts"].values()) == [1, 2]
    assert tuple(f.affected_files) == ("a.jpg", "b.jpg", "d.jpg")


def test_multi_lens_rule() -> None:
    rule = MultiLensRule()
    uniform_ctx = make_context(
        photos=(
            make_photo("a.jpg", lens_model="RF 24mm"),
            make_photo("b.jpg", lens_model="rf 24mm "),
            make_photo("c.jpg"),
        )
    )
    assert rule.evaluate(uniform_ctx) == ()

    multi_ctx = make_context(
        photos=(
            make_photo("b.jpg", lens_model="FE 35mm"),
            make_photo("a.jpg", lens_model="RF 24mm"),
            make_photo("c.jpg"),
        )
    )
    findings = rule.evaluate(multi_ctx)
    assert len(findings) == 1
    f = findings[0]
    assert f.rule_id == "multi_lens"
    assert f.scope == Scope.DATASET
    assert f.severity == Severity.ATTENTION
    assert sorted(f.details["counts"].values()) == [1, 1]
    assert any("24mm" in key for key in f.details["counts"])
    assert any("35mm" in key for key in f.details["counts"])
    assert tuple(f.affected_files) == ("a.jpg", "b.jpg")


def test_focal_variation_rule_rounding_and_invalid_values() -> None:
    rule = FocalVariationRule()

    # Pas d'arrondi à 1.0 mm : 24.1 et 24.3 -> même groupe ; None, <= 0, NaN, inf ignorés
    coarse_ctx = make_context(
        photos=(
            make_photo("a.jpg", focal_length_mm=24.1),
            make_photo("b.jpg", focal_length_mm=24.3),
            make_photo("none.jpg", focal_length_mm=None),
            make_photo("zero.jpg", focal_length_mm=0.0),
            make_photo("neg.jpg", focal_length_mm=-5.0),
            make_photo("nan.jpg", focal_length_mm=float("nan")),
            make_photo("inf.jpg", focal_length_mm=float("inf")),
        ),
        config=_config_with_analysis(focal_group_rounding_mm=1.0),
    )
    assert rule.evaluate(coarse_ctx) == ()

    # Pas à 0.1 mm explicite puis repli sur NaN -> 2 groupes
    split_photos = (
        make_photo("b.jpg", focal_length_mm=24.3, focal_length_35mm=40.0),
        make_photo("a.jpg", focal_length_mm=24.1, focal_length_35mm=36.0),
        make_photo("c.jpg", focal_length_mm=24.3, focal_length_35mm=float("nan")),
        make_photo("ignored.jpg", focal_length_mm=0.0, focal_length_35mm=10.0),
    )
    f_fine = rule.evaluate(
        make_context(split_photos, config=_config_with_analysis(focal_group_rounding_mm=0.1))
    )
    assert len(f_fine) == 1
    f = f_fine[0]
    assert f.rule_id == "focal_variation"
    assert f.severity == Severity.ATTENTION
    assert dict(f.details["focal_35mm_range"]) == {"min": 36.0, "max": 40.0}
    assert f.details["groups"] == (
        {"focal_mm": 24.1, "count": 1, "files": ("a.jpg",)},
        {"focal_mm": 24.3, "count": 2, "files": ("b.jpg", "c.jpg")},
    )
    assert set(f.affected_files) == {"a.jpg", "b.jpg", "c.jpg"}

    f_nan = rule.evaluate(
        make_context(split_photos, config=_config_with_analysis(focal_group_rounding_mm=float("nan")))
    )
    assert len(f_nan) == 1

    # Sans focal_length_35mm valide -> focal_35mm_range vaut None
    no_35 = make_context(
        photos=(
            make_photo("a.jpg", focal_length_mm=24.0, focal_length_35mm=None),
            make_photo("b.jpg", focal_length_mm=50.0, focal_length_35mm=0.0),
        )
    )
    assert rule.evaluate(no_35)[0].details["focal_35mm_range"] is None


@pytest.mark.parametrize(
    "findings_in",
    [
        (),
        (make_finding("multi_camera", Severity.ATTENTION, ("a.jpg",)),),
        (make_finding("focal_variation", Severity.ATTENTION, ("a.jpg",)),),
        (
            make_finding("multi_camera", Severity.ATTENTION, ("a.jpg",)),
            make_finding("format_mix", Severity.ATTENTION, ("b.jpg",)),
        ),
    ],
)
def test_mixed_equipment_rule_requires_both_upstream_findings(
    findings_in: tuple[Any, ...],
) -> None:
    assert MixedEquipmentRule().evaluate(make_context(findings=findings_in)) == ()


def test_mixed_equipment_rule_triggers_avertissement() -> None:
    f_cam = make_finding("multi_camera", Severity.ATTENTION, ("b.jpg", "a.jpg"))
    f_foc = make_finding("focal_variation", Severity.ATTENTION, ("c.jpg", "a.jpg"))
    f_other = make_finding("format_mix", Severity.ATTENTION, ("z.jpg",))

    findings = MixedEquipmentRule().evaluate(make_context(findings=(f_cam, f_foc, f_other)))
    assert len(findings) == 1
    f = findings[0]
    assert f.rule_id == "mixed_equipment"
    assert f.scope == Scope.DATASET
    assert f.severity == Severity.AVERTISSEMENT
    assert f.details["sources"] == ("multi_camera", "focal_variation")
    assert tuple(f.affected_files) == ("a.jpg", "b.jpg", "c.jpg")


def test_mixed_orientation_rule() -> None:
    rule = MixedOrientationRule()
    swap_tag = min(SWAP_ORIENTATION_TAGS)

    # Paysage + carré + inconnu -> pas de mixte ; portrait seul -> pas de mixte
    only_landscape = make_context(
        photos=(
            make_photo("a.jpg", width_raw=4000, height_raw=3000),
            make_photo("sq.jpg", width_raw=3000, height_raw=3000),
            make_photo(
                "unk.jpg",
                width_raw=None,
                height_raw=None,
                read_result=ReadResult.UNREADABLE,
            ),
        )
    )
    assert rule.evaluate(only_landscape) == ()
    assert (
        rule.evaluate(
            make_context(photos=(make_photo("p.jpg", width_raw=3000, height_raw=4000),))
        )
        == ()
    )

    # Photo tournée via tag EXIF : raw 4000x3000 -> effective 3000x4000 (portrait)
    mixed = make_context(
        photos=(
            make_photo("land.jpg", width_raw=4000, height_raw=3000, orientation_tag=1),
            make_photo("port.jpg", width_raw=4000, height_raw=3000, orientation_tag=swap_tag),
            make_photo("sq.jpg", width_raw=1000, height_raw=1000),
            make_photo(
                "unk.jpg",
                width_raw=None,
                height_raw=None,
                read_result=ReadResult.UNREADABLE,
            ),
        )
    )
    findings = rule.evaluate(mixed)
    assert len(findings) == 1
    f = findings[0]
    assert f.rule_id == "mixed_orientation"
    assert f.scope == Scope.DATASET
    assert f.severity == Severity.ATTENTION
    assert dict(f.details) == {
        "landscape_count": 1,
        "portrait_count": 1,
        "files_with_rotation_tag": 1,
    }
    assert tuple(f.affected_files) == ("land.jpg", "port.jpg")


def test_dimension_variation_rule() -> None:
    rule = DimensionVariationRule()
    swap_tag = min(SWAP_ORIENTATION_TAGS)

    # Même dimension effective après swap EXIF (4000x3000 normal vs 3000x4000 pivoté) + illisible ignorée
    same_eff = make_context(
        photos=(
            make_photo("a.jpg", width_raw=4000, height_raw=3000, orientation_tag=1),
            make_photo("b.jpg", width_raw=3000, height_raw=4000, orientation_tag=swap_tag),
            make_photo(
                "bad.jpg",
                width_raw=None,
                height_raw=None,
                read_result=ReadResult.UNREADABLE,
            ),
        )
    )
    assert rule.evaluate(same_eff) == ()

    distinct = make_context(
        photos=(
            make_photo("b.jpg", width_raw=4000, height_raw=3000),
            make_photo("a.jpg", width_raw=1000, height_raw=1000),
            make_photo("c.jpg", width_raw=1000, height_raw=1000),
            make_photo(
                "bad.jpg",
                width_raw=None,
                height_raw=None,
                read_result=ReadResult.UNREADABLE,
            ),
        )
    )
    findings = rule.evaluate(distinct)
    assert len(findings) == 1
    f = findings[0]
    assert f.rule_id == "dimension_variation"
    assert f.severity == Severity.ATTENTION
    assert sorted(f.details["counts"].values()) == [1, 2]
    assert tuple(f.affected_files) == ("a.jpg", "b.jpg", "c.jpg")


def test_exposure_distribution_rule() -> None:
    rule = ExposureDistributionRule()
    assert rule.evaluate(make_context()) == ()
    assert (
        rule.evaluate(
            make_context(
                photos=(
                    make_photo(
                        "a.jpg",
                        aperture_f=float("nan"),
                        exposure_time_s=float("-inf"),
                    ),
                )
            )
        )
        == ()
    )

    # Champs partiels (ISO seul -> aperture et exposure_time à None)
    f_partial = rule.evaluate(
        make_context(photos=(make_photo("a.jpg", iso=100), make_photo("b.jpg")))
    )[0]
    assert f_partial.details["aperture"] is None
    assert f_partial.details["exposure_time"] is None
    assert dict(f_partial.details["iso"]) == {
        "min": 100,
        "median": 100,
        "max": 100,
        "counts": {"100": 1},
    }
    assert f_partial.affected_files == ("a.jpg",)

    ctx = make_context(
        photos=(
            make_photo("a.jpg", aperture_f=2.0, iso=100, exposure_time_s=0.01),
            make_photo("b.jpg", aperture_f=4.0, iso=400, exposure_time_s=0.02),
            make_photo(
                "c.jpg",
                aperture_f=float("nan"),
                iso=100,
                exposure_time_s=float("inf"),
            ),
        )
    )
    f_exp = rule.evaluate(ctx)[0]
    assert f_exp.rule_id == "exposure_distribution"
    assert f_exp.scope == Scope.DATASET
    assert f_exp.severity == Severity.INFORMATION
    assert dict(f_exp.details["aperture"]) == {
        "min": 2.0,
        "median": 3.0,
        "max": 4.0,
        "counts": {"2.0": 1, "4.0": 1},
    }
    assert dict(f_exp.details["iso"]) == {
        "min": 100,
        "median": 100,
        "max": 400,
        "counts": {"100": 2, "400": 1},
    }
    assert dict(f_exp.details["exposure_time"]) == {
        "min": 0.01,
        "median": 0.015,
        "max": 0.02,
        "counts": {"0.01": 1, "0.02": 1},
    }
    assert set(f_exp.affected_files) == {"a.jpg", "b.jpg", "c.jpg"}

    # Normalisation -0.0 -> 0.0 et exclusion des booléens
    dist = ExposureDistributionRule._distribution([-0.0, True, False, 2.0])
    assert dist == {"min": 0.0, "median": 1.0, "max": 2.0, "counts": {"0.0": 1, "2.0": 1}}


def test_white_balance_variation_rule() -> None:
    rule = WhiteBalanceVariationRule()
    same_wb = make_context(
        photos=(
            make_photo("a.jpg", white_balance="Auto"),
            make_photo("b.jpg", white_balance="Auto"),
            make_photo("c.jpg", white_balance=None),
        )
    )
    assert rule.evaluate(same_wb) == ()

    # Une simple différence de casse ou d'espaces ne crée pas deux groupes.
    case_only_wb = make_context(
        photos=(
            make_photo("a.jpg", white_balance="auto"),
            make_photo("b.jpg", white_balance="AUTO"),
            make_photo("c.jpg", white_balance=" Auto "),
            make_photo("d.jpg", white_balance=None),
        )
    )
    assert rule.evaluate(case_only_wb) == ()

    mixed_wb = make_context(
        photos=(
            make_photo("b.jpg", white_balance="Daylight"),
            make_photo("a.jpg", white_balance="Auto"),
            make_photo("c.jpg", white_balance=None),
        )
    )
    findings = rule.evaluate(mixed_wb)
    assert len(findings) == 1
    f = findings[0]
    assert f.rule_id == "white_balance_variation"
    assert f.scope == Scope.DATASET
    assert f.severity == Severity.ATTENTION
    assert "groups" in f.details
    assert "counts" not in f.details
    assert len(f.details["groups"]) == 2
    assert tuple(f.affected_files) == ("a.jpg", "b.jpg")


# ---------------------------------------------------------------------------
# Règles temporelles : CaptureSpan, CloseCaptures, BurstSeries, TimeRegularity
# ---------------------------------------------------------------------------


def test_capture_span_rule_per_comparable_cohort() -> None:
    rule = CaptureSpanRule()
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    tz = timezone(timedelta(hours=2))
    t1 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=tz)

    c_empty = make_cohort([], base="naive")
    c_single = make_cohort([make_dated("single.jpg", t0)], base="naive")
    c_naive = make_cohort(
        [
            make_dated("n1.jpg", t0),
            make_dated(
                "n2.jpg",
                t0 + timedelta(seconds=10),
                refined=t0 + timedelta(seconds=10, microseconds=500_000),
            ),
        ],
        base="naive",
    )
    c_aware = make_cohort(
        [
            make_dated("w1.jpg", t1),
            make_dated("w2.jpg", t1 + timedelta(seconds=5)),
        ],
        base="offset-aware",
    )

    stats = make_stats(cohorts=(c_empty, c_single, c_naive, c_aware))
    findings = rule.evaluate(make_context(stats=stats))
    assert len(findings) == 2
    assert findings[0].rule_id == "capture_span"
    assert findings[0].severity == Severity.INFORMATION
    assert dict(findings[0].details) == {
        "base": "naive",
        "count": 2,
        "start": t0.isoformat(),
        "end": (t0 + timedelta(seconds=10)).isoformat(),
        "duration_s": 10.5,
    }
    assert findings[0].affected_files == ("n1.jpg", "n2.jpg")
    assert findings[1].details["base"] == "offset-aware"
    assert findings[1].details["duration_s"] == 5.0


@pytest.mark.parametrize("bad_threshold", [0.0, -0.5, float("nan"), float("inf")])
def test_close_captures_rule_ignores_invalid_threshold(bad_threshold: float) -> None:
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    c_fast = make_cohort(
        [make_dated("a.jpg", t0), make_dated("b.jpg", t0 + timedelta(milliseconds=200))]
    )
    ctx = make_context(
        config=_config_with_analysis(burst_interval_seconds=bad_threshold),
        stats=make_stats(cohorts=(c_fast,)),
    )
    assert CloseCapturesRule().evaluate(ctx) == ()


def test_close_captures_rule_inclusive_boundary_aware_and_details_cap() -> None:
    rule = CloseCapturesRule()
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    u0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)

    # Delta == seuil (1.0 s) déclenche (borne inclusive) ; cohorte aware à 0.5 s aussi
    c_exact = make_cohort([make_dated("a.jpg", t0), make_dated("b.jpg", t0 + timedelta(seconds=1))])
    c_aware = make_cohort(
        [
            make_dated("z.jpg", u0),
            make_dated("y.jpg", u0 + timedelta(seconds=0.5)),
            make_dated("x.jpg", u0 + timedelta(seconds=5.0)),
        ],
        base="offset-aware",
    )
    f_aware = rule.evaluate(
        make_context(
            config=_config_with_analysis(burst_interval_seconds=1.0),
            stats=make_stats(cohorts=(c_exact, c_aware)),
        )
    )
    assert len(f_aware) == 2
    assert f_aware[0].details == {
        "base": "naive",
        "pairs_count": 1,
        "threshold_s": 1.0,
        "pairs": ({"first": "a.jpg", "second": "b.jpg", "delta_s": 1.0},),
    }
    assert f_aware[0].affected_files == ("a.jpg", "b.jpg")
    assert f_aware[1].details == {
        "base": "offset-aware",
        "pairs_count": 1,
        "threshold_s": 1.0,
        "pairs": ({"first": "z.jpg", "second": "y.jpg", "delta_s": 0.5},),
    }
    assert f_aware[1].affected_files == ("y.jpg", "z.jpg")

    # 505 paires rapprochées -> details["pairs"] plafonné à 500, affected_files complet (506)
    entries = [make_dated(f"p_{i:04d}.jpg", t0 + timedelta(milliseconds=100 * i)) for i in range(506)]
    c_many = make_cohort(entries)
    findings = rule.evaluate(
        make_context(
            config=_config_with_analysis(burst_interval_seconds=1.0),
            stats=make_stats(cohorts=(c_many,)),
        )
    )
    assert len(findings) == 1
    f = findings[0]
    assert f.rule_id == "close_captures"
    assert f.details["pairs_count"] == 505
    assert len(f.details["pairs"]) == 500
    assert len(f.affected_files) == 506


@pytest.mark.parametrize(
    ("threshold", "min_length"),
    [
        (0.0, 3),
        (-1.0, 3),
        (float("nan"), 3),
        (1.0, 1),
    ],
)
def test_burst_series_rule_ignores_invalid_config(threshold: float, min_length: int) -> None:
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    c_fast = make_cohort([make_dated(f"p{i}.jpg", t0 + timedelta(seconds=0.2 * i)) for i in range(4)])
    ctx = make_context(
        config=_config_with_analysis(burst_interval_seconds=threshold, burst_min_length=min_length),
        stats=make_stats(cohorts=(c_fast,)),
    )
    assert BurstSeriesRule().evaluate(ctx) == ()


def test_burst_series_rule_runs_boundaries_and_aggregates_cohorts() -> None:
    rule = BurstSeriesRule()
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    t1 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)

    # Cohorte vide et rupture > 1.0 s (1.1 s) entre deux séries de 2 -> aucune rafale
    c_empty = make_cohort([], base="naive")
    c_short = make_cohort(
        [
            make_dated("s1.jpg", t0),
            make_dated("s2.jpg", t0 + timedelta(seconds=0.5)),
            make_dated("s3.jpg", t0 + timedelta(seconds=1.6)),
            make_dated("s4.jpg", t0 + timedelta(seconds=2.0)),
        ],
        base="naive",
    )
    assert (
        rule.evaluate(
            make_context(
                config=_config_with_analysis(burst_interval_seconds=1.0, burst_min_length=3),
                stats=make_stats(cohorts=(c_empty, c_short)),
            )
        )
        == ()
    )

    # Série de 2 (< 3), trou de 2 s, série de 3, trou > 1.0 s (1.2 s), série de 3 + cohorte aware (4)
    c_naive = make_cohort(
        [
            make_dated("a1.jpg", t0),
            make_dated("a2.jpg", t0 + timedelta(seconds=0.5)),
            make_dated("b1.jpg", t0 + timedelta(seconds=2.5)),
            make_dated("b2.jpg", t0 + timedelta(seconds=2.9)),
            make_dated("b3.jpg", t0 + timedelta(seconds=3.3)),
            make_dated("c1.jpg", t0 + timedelta(seconds=4.5)),
            make_dated("c2.jpg", t0 + timedelta(seconds=4.9)),
            make_dated("c3.jpg", t0 + timedelta(seconds=5.3)),
        ],
        base="naive",
    )
    c_aware = make_cohort(
        [
            make_dated("w1.jpg", t1),
            make_dated("w2.jpg", t1 + timedelta(seconds=0.2)),
            make_dated("w3.jpg", t1 + timedelta(seconds=0.4)),
            make_dated("w4.jpg", t1 + timedelta(seconds=0.6)),
        ],
        base="offset-aware",
    )

    findings = rule.evaluate(
        make_context(
            config=_config_with_analysis(burst_interval_seconds=1.0, burst_min_length=3),
            stats=make_stats(cohorts=(c_naive, c_aware)),
        )
    )
    assert len(findings) == 1
    f = findings[0]
    assert f.rule_id == "burst_series"
    assert f.severity == Severity.INFORMATION
    assert len(f.details["series"]) == 3
    assert f.details["threshold_s"] == 1.0
    assert [s["length"] for s in f.details["series"]] == [3, 3, 4]
    assert f.details["series"][0]["files"] == ("b1.jpg", "b2.jpg", "b3.jpg")
    assert f.details["series"][1]["files"] == ("c1.jpg", "c2.jpg", "c3.jpg")
    assert f.details["series"][2]["base"] == "offset-aware"
    assert tuple(f.affected_files) == (
        "b1.jpg", "b2.jpg", "b3.jpg",
        "c1.jpg", "c2.jpg", "c3.jpg",
        "w1.jpg", "w2.jpg", "w3.jpg", "w4.jpg",
    )


def test_burst_series_rule_includes_exact_threshold() -> None:
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    cohort = make_cohort(
        [
            make_dated("a.jpg", t0),
            make_dated("b.jpg", t0 + timedelta(seconds=1)),
            make_dated("c.jpg", t0 + timedelta(seconds=2)),
        ]
    )
    findings = BurstSeriesRule().evaluate(
        make_context(
            config=_config_with_analysis(burst_interval_seconds=1.0, burst_min_length=3),
            stats=make_stats(cohorts=(cohort,)),
        )
    )
    assert len(findings) == 1
    assert findings[0].details["series"][0]["length"] == 3
    assert findings[0].affected_files == ("a.jpg", "b.jpg", "c.jpg")


@pytest.mark.parametrize(
    "override",
    [
        {"regularity_run_min_length": 0},
        {"regularity_tolerance_ratio": 0.0},
        {"regularity_tolerance_ratio": math.nan},
        {"regularity_break_factor": -1.0},
        {"regularity_break_factor": float("inf")},
        {"regularity_significant_coverage": 0.0},
        {"regularity_significant_coverage": float("nan")},
    ],
)
def test_time_regularity_rule_ignores_invalid_config(override: dict[str, Any]) -> None:
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    c_six = make_cohort([make_dated(f"p{i}.jpg", t0 + timedelta(seconds=2 * i)) for i in range(6)])
    ctx = make_context(
        config=_config_with_analysis(**override),
        stats=make_stats(cohorts=(c_six,)),
    )
    assert TimeRegularityRule().evaluate(ctx) == ()


def test_time_regularity_rule_short_and_zero_delta_cohorts() -> None:
    rule = TimeRegularityRule()
    t0 = datetime(2026, 6, 1, 10, 0, 0)

    # Cohorte trop courte (< run_min_length + 1 = 6) -> muette
    c_short = make_cohort([make_dated(f"s{i}.jpg", t0 + timedelta(seconds=2 * i)) for i in range(5)])
    assert (
        rule.evaluate(
            make_context(
                config=_config_with_analysis(regularity_run_min_length=5),
                stats=make_stats(cohorts=(c_short,)),
            )
        )
        == ()
    )

    # Aucun delta positif -> time_regularity_none et recommandation vide
    c_zero = make_cohort([make_dated(f"z{i}.jpg", t0) for i in range(6)])
    f_zero = rule.evaluate(
        make_context(
            config=_config_with_analysis(regularity_run_min_length=5),
            stats=make_stats(cohorts=(c_zero,)),
        )
    )[0]
    assert f_zero.rule_id == "time_regularity"
    assert f_zero.severity == Severity.INFORMATION
    assert f_zero.recommendation == ""
    assert dict(f_zero.details) == {"base": "naive", "count": 6, "reason": "no_positive_delta"}
    assert tuple(f_zero.affected_files) == tuple(f"z{i}.jpg" for i in range(6))


def test_time_regularity_rule_runs_breaks_secondary_and_mode_tie_break() -> None:
    rule = TimeRegularityRule()
    t0 = datetime(2026, 6, 1, 10, 0, 0)

    # Série régulière [2, 2, 2, 2, 2] + coupure 15 + régime secondaire 6x3 + delta isolé 2.0 en fin + subsec
    deltas_s = (0, 2, 4, 6, 8, 10, 25, 31, 37, 43, 45)
    entries = [
        make_dated(f"r_{i:02d}.jpg", t0 + timedelta(seconds=offset), subsec="000" if i == 0 else None)
        for i, offset in enumerate(deltas_s)
    ]
    c_mixed = make_cohort(entries)
    stats = make_stats(
        cohorts=(c_mixed,),
        dates_missing_count=1,
        dates_unparseable_count=1,
    )
    f_reg = rule.evaluate(
        make_context(
            config=_config_with_analysis(
                regularity_run_min_length=5,
                regularity_tolerance_ratio=0.2,
                regularity_break_factor=5.0,
                regularity_significant_coverage=0.2,
            ),
            stats=stats,
        )
    )[0]
    assert f_reg.severity == Severity.INFORMATION
    assert f_reg.details["delta_ref_s"] == 2.0
    assert f_reg.details["mode_s"] == 2.0
    assert f_reg.details["coverage_percent"] == 54.5
    assert f_reg.details["significant"] is True
    assert f_reg.details["breaks_count"] == 1
    assert f_reg.details["breaks_deltas_s"] == (15.0,)
    assert [dict(x) for x in f_reg.details["secondary_regimes"]] == [{"delta_s": 6.0, "count": 3}]
    assert f_reg.details["photos_without_date_excluded"] == 2
    assert f_reg.details["mode_rounding_s"] == 0.1
    assert tuple(f_reg.affected_files) == tuple(f"r_{i:02d}.jpg" for i in range(6))
    assert (
        f_reg.recommendation
        == "La régularité est un indice de contexte, pas un critère de qualité."
    )

    # Delta nul mélangé (ignoré des régimes) + série régulière atteignant la fin de la cohorte
    end_offsets = (0, 0, 2, 4, 6, 8)
    c_end = make_cohort(
        [make_dated(f"e{i}.jpg", t0 + timedelta(seconds=off)) for i, off in enumerate(end_offsets)]
    )
    f_end = rule.evaluate(
        make_context(
            config=_config_with_analysis(regularity_run_min_length=3),
            stats=make_stats(cohorts=(c_end,)),
        )
    )[0]
    assert f_end.details["secondary_regimes"] == ()
    assert f_end.details["breaks_count"] == 0
    assert f_end.details["coverage_percent"] == 83.3
    assert f_end.affected_files == ("e1.jpg", "e2.jpg", "e3.jpg", "e4.jpg", "e5.jpg")

    # Départage d'ex-æquo sur le mode : deux deltas à 2.0 et deux à 3.0 -> min(2.0, 3.0) = 2.0
    tie_offsets = (0, 2, 4, 7, 10)
    c_tie = make_cohort(
        [make_dated(f"t{i}.jpg", t0 + timedelta(seconds=off)) for i, off in enumerate(tie_offsets)]
    )
    f_tie = rule.evaluate(
        make_context(
            config=_config_with_analysis(regularity_run_min_length=2, regularity_tolerance_ratio=0.25),
            stats=make_stats(cohorts=(c_tie,)),
        )
    )[0]
    assert f_tie.details["delta_ref_s"] == 2.5
    assert f_tie.details["mode_s"] == 2.0


def test_time_regularity_rule_no_qualifying_run_fallback() -> None:
    rule = TimeRegularityRule()
    t0 = datetime(2026, 6, 1, 10, 0, 0)

    # Cas 1 : petits segments in_run de longueur 1 (< 5) rejetés -> repli sur toutes les entrées
    c_short_in_run = make_cohort(
        [make_dated(f"n{i}.jpg", t0 + timedelta(seconds=off)) for i, off in enumerate((0, 1, 6, 7, 12, 13))]
    )
    f1 = rule.evaluate(
        make_context(
            config=_config_with_analysis(regularity_run_min_length=5),
            stats=make_stats(cohorts=(c_short_in_run,)),
        )
    )[0]
    assert f1.details["coverage_percent"] == 0.0
    assert f1.details["significant"] is False
    assert f1.details["mode_rounding_s"] == 1.0
    assert f1.affected_files == tuple(f"n{i}.jpg" for i in range(6))

    # Cas 2 : aucun delta dans la tolérance -> régimes secondaires peuplés + repli complet
    c_no_in_run = make_cohort(
        [make_dated(f"m{i}.jpg", t0 + timedelta(seconds=off)) for i, off in enumerate((0, 1, 6, 7, 12))]
    )
    f2 = rule.evaluate(
        make_context(
            config=_config_with_analysis(
                regularity_run_min_length=3,
                regularity_tolerance_ratio=0.2,
                regularity_significant_coverage=0.2,
            ),
            stats=make_stats(cohorts=(c_no_in_run,)),
        )
    )[0]
    assert f2.details["coverage_percent"] == 0.0
    assert f2.affected_files == tuple(f"m{i}.jpg" for i in range(5))
    assert f2.details["secondary_regimes"] == (
        {"delta_s": 1.0, "count": 2},
        {"delta_s": 5.0, "count": 2},
    )


# ---------------------------------------------------------------------------
# Repli sur dictionnaire analysis vide
# ---------------------------------------------------------------------------


def test_threshold_rules_fallback_when_analysis_config_keys_absent() -> None:
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    cohort = make_cohort(
        [make_dated(f"p{i}.jpg", t0 + timedelta(seconds=0.3 * i)) for i in range(6)],
        base="naive",
    )
    photos = (
        make_photo("a.jpg", focal_length_mm=24.2),
        make_photo("b.jpg", focal_length_mm=24.4),
    )
    ctx = make_context(
        photos=photos,
        config={"analysis": {}},
        stats=make_stats(cohorts=(cohort,)),
    )
    assert len(FocalVariationRule().evaluate(ctx)) == 1
    assert len(CloseCapturesRule().evaluate(ctx)) == 1
    assert len(BurstSeriesRule().evaluate(ctx)) == 1
    assert len(TimeRegularityRule().evaluate(ctx)) == 1