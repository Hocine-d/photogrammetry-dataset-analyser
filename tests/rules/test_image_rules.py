"""Tests des règles de portée « photo » (rules.image_rules)."""

from __future__ import annotations

from core.models import GpsState, ReadResult, Scope, Severity
from rules.image_rules import (
    ApertureHighRule,
    ExifWarningRule,
    FlashFiredRule,
    GpsIncompleteRule,
    IsoHighRule,
    SlowShutterRule,
    UnreadableFileRule,
)
from tests.factories import make_context, make_photo, make_stats


class TestUnreadableFileRule:
    def test_reports_only_unreadable_files(self) -> None:
        context = make_context(
            photos=(
                make_photo("bad.jpg", read_result=ReadResult.UNREADABLE, read_error="boom"),
                make_photo("ok.jpg"),
            )
        )
        findings = UnreadableFileRule().evaluate(context)
        assert len(findings) == 1
        finding = findings[0]
        assert finding.rule_id == "unreadable_file"
        assert finding.severity == Severity.PROBLEMATIQUE
        assert finding.affected_files == ("bad.jpg",)
        assert finding.details["read_error"] == "boom"

    def test_no_unreadable_file_no_finding(self) -> None:
        assert UnreadableFileRule().evaluate(make_context(photos=(make_photo(),))) == ()


class TestExifWarningRule:
    def test_reports_warnings(self) -> None:
        context = make_context(
            photos=(
                make_photo("a.jpg", exif_warnings=("w1", "w2")),
                make_photo("b.jpg"),
            )
        )
        findings = ExifWarningRule().evaluate(context)
        assert len(findings) == 1
        assert findings[0].affected_files == ("a.jpg",)
        assert findings[0].details["messages"] == ("w1", "w2")
        assert "w1 ; w2" in findings[0].message

    def test_clean_file_has_no_finding(self) -> None:
        assert ExifWarningRule().evaluate(make_context(photos=(make_photo(),))) == ()


class TestApertureHighRule:
    def test_threshold_is_inclusive(self) -> None:
        context = make_context(
            photos=(
                make_photo("at.jpg", aperture_f=16.0),
                make_photo("above.jpg", aperture_f=22.0),
                make_photo("below.jpg", aperture_f=15.9),
                make_photo("none.jpg"),
            )
        )
        findings = ApertureHighRule().evaluate(context)
        assert [f.affected_files for f in findings] == [("above.jpg",), ("at.jpg",)]
        assert findings[0].severity == Severity.ATTENTION

    def test_custom_threshold(self) -> None:
        context = make_context(
            photos=(make_photo("a.jpg", aperture_f=8.0),),
            config={"analysis": {"aperture_warning_from": 8.0}},
        )
        findings = ApertureHighRule().evaluate(context)
        assert len(findings) == 1
        assert findings[0].details == {"aperture_f": 8.0, "threshold": 8.0}


class TestIsoHighRule:
    def test_threshold_is_inclusive(self) -> None:
        context = make_context(
            photos=(
                make_photo("at.jpg", iso=1600),
                make_photo("above.jpg", iso=3200),
                make_photo("below.jpg", iso=800),
                make_photo("none.jpg"),
            )
        )
        findings = IsoHighRule().evaluate(context)
        assert [f.affected_files for f in findings] == [("above.jpg",), ("at.jpg",)]

    def test_custom_threshold(self) -> None:
        context = make_context(
            photos=(make_photo("a.jpg", iso=800),),
            config={"analysis": {"high_iso_warning_from": 800}},
        )
        findings = IsoHighRule().evaluate(context)
        assert len(findings) == 1
        assert findings[0].details == {"iso": 800, "threshold": 800}


class TestSlowShutterRule:
    def test_insufficient_sample_prevents_evaluation(self) -> None:
        context = make_context(
            photos=(make_photo("a.jpg", exposure_time_s=1.0),),
            stats=make_stats(exposure_time_median_s=0.01, exposure_time_sample_count=3),
        )
        assert SlowShutterRule().evaluate(context) == ()

    def test_missing_median_prevents_evaluation(self) -> None:
        context = make_context(
            photos=(make_photo("a.jpg", exposure_time_s=1.0),),
            stats=make_stats(exposure_time_median_s=None, exposure_time_sample_count=100),
        )
        assert SlowShutterRule().evaluate(context) == ()

    def test_limit_is_max_of_minimum_and_factor_times_median(self) -> None:
        config = {
            "analysis": {
                "slow_shutter_min_s": 0.05,
                "slow_shutter_factor": 4.0,
                "slow_shutter_min_sample": 3,
            }
        }
        context = make_context(
            photos=(
                make_photo("at.jpg", exposure_time_s=0.2),
                make_photo("above.jpg", exposure_time_s=0.5),
                make_photo("below.jpg", exposure_time_s=0.19),
                make_photo("none.jpg"),
            ),
            config=config,
            stats=make_stats(exposure_time_median_s=0.05, exposure_time_sample_count=10),
        )
        findings = SlowShutterRule().evaluate(context)
        assert [f.affected_files for f in findings] == [("above.jpg",), ("at.jpg",)]
        assert findings[0].details["limit_s"] == 0.2

    def test_minimum_threshold_wins_when_factor_is_low(self) -> None:
        config = {
            "analysis": {
                "slow_shutter_min_s": 0.2,
                "slow_shutter_factor": 2.0,
                "slow_shutter_min_sample": 1,
            }
        }
        context = make_context(
            photos=(make_photo("a.jpg", exposure_time_s=0.2),),
            config=config,
            stats=make_stats(exposure_time_median_s=0.01, exposure_time_sample_count=10),
        )
        assert len(SlowShutterRule().evaluate(context)) == 1


class TestFlashFiredRule:
    def test_reports_only_fired_flash(self) -> None:
        context = make_context(
            photos=(
                make_photo("fired.jpg", flash_fired=True),
                make_photo("not_fired.jpg", flash_fired=False),
                make_photo("unknown.jpg", flash_fired=None),
            )
        )
        findings = FlashFiredRule().evaluate(context)
        assert len(findings) == 1
        finding = findings[0]
        assert finding.rule_id == "flash_fired"
        assert finding.severity == Severity.INFORMATION
        assert finding.scope == Scope.PHOTO
        assert finding.affected_files == ("fired.jpg",)
        assert finding.details == {"flash_fired": True}
        assert finding.message
        assert finding.recommendation

    def test_non_fired_and_unknown_flash_are_ignored(self) -> None:
        context = make_context(
            photos=(
                make_photo("a.jpg", flash_fired=False),
                make_photo("b.jpg", flash_fired=None),
            )
        )
        assert FlashFiredRule().evaluate(context) == ()


class TestGpsIncompleteRule:
    def test_reports_only_incomplete_gps(self) -> None:
        context = make_context(
            photos=(
                make_photo("incomplete.jpg", gps_state=GpsState.INCOMPLETE),
                make_photo("ok.jpg", gps_state=GpsState.OK),
                make_photo("absent.jpg", gps_state=GpsState.ABSENT),
            )
        )
        findings = GpsIncompleteRule().evaluate(context)
        assert len(findings) == 1
        assert findings[0].affected_files == ("incomplete.jpg",)
        assert findings[0].details == {"gps_state": "incomplete"}
        assert findings[0].severity == Severity.ATTENTION
