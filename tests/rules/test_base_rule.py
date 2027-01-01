"""Tests des briques de règles : normalisation, groupements, BaseRule."""

from __future__ import annotations

from types import MappingProxyType

import pytest

from core.models import Scope, Severity
from rules.base_rule import (
    SWAP_ORIENTATION_TAGS,
    BaseRule,
    camera_group,
    dimension_group,
    focal_group,
    format_group_details,
    group_by_display,
    lens_group,
    normalize_text_key,
    white_balance_group,
)
from tests.factories import make_context, make_photo


class DummyRule(BaseRule):
    rule_id = "iso_high"
    scope = Scope.PHOTO
    severity = Severity.ATTENTION

    def evaluate(self, context):  # pragma: no cover - non utilisé ici
        return ()


class TestNormalization:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Canon", "canon"),
            ("  Canon   EOS  ", "canon eos"),
            ("RF 24-70mm", "rf 24-70mm"),
            ("NIKON", "nikon"),
        ],
    )
    def test_normalize_text_key(self, text: str, expected: str) -> None:
        assert normalize_text_key(text) == expected

    def test_orientation_tags(self) -> None:
        assert SWAP_ORIENTATION_TAGS == frozenset({5, 6, 7, 8})


class TestGrouping:
    def test_camera_group_merges_make_repetition(self) -> None:
        with_brand = make_photo("a.jpg", camera_make="Canon", camera_model="Canon EOS 550D")
        without_brand = make_photo("b.jpg", camera_make="Canon", camera_model="EOS 550D")

        assert camera_group(with_brand) == ("canon eos 550d", "Canon EOS 550D")
        assert camera_group(without_brand)[0] == camera_group(with_brand)[0]

    def test_camera_group_none_when_no_camera(self) -> None:
        assert camera_group(make_photo()) == (None, None)

    def test_lens_group_normalizes_key_but_keeps_display(self) -> None:
        photo = make_photo(lens_model="RF 24-70mm")
        assert lens_group(photo) == ("rf 24-70mm", "RF 24-70mm")
        assert lens_group(make_photo(lens_model="   ")) == (None, None)
        assert lens_group(make_photo()) == (None, None)

    def test_focal_group_rounds_and_skips_invalid(self) -> None:
        assert focal_group(make_photo(focal_length_mm=35.04), 0.1) == (35.0, 35.0)
        assert focal_group(make_photo(focal_length_mm=0.0), 0.1) == (None, 0.0)
        assert focal_group(make_photo(focal_length_mm=None), 0.1) == (None, 0.0)

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_focal_group_skips_non_finite_values(self, value: float) -> None:
        photo = make_photo(focal_length_mm=value)
        assert focal_group(photo, 0.1) == (None, 0.0)

    def test_white_balance_group_normalizes_key_but_keeps_display(self) -> None:
        assert white_balance_group(make_photo(white_balance="Auto")) == ("auto", "Auto")
        assert white_balance_group(make_photo(white_balance="AUTO")) == ("auto", "AUTO")
        assert white_balance_group(make_photo(white_balance=" auto ")) == ("auto", " auto ")
        assert white_balance_group(make_photo(white_balance="   ")) == (None, None)
        assert white_balance_group(make_photo()) == (None, None)

    def test_dimension_group(self) -> None:
        photo = make_photo(width_effective=6000, height_effective=4000)
        assert dimension_group(photo) == ((6000, 4000), "6000×4000")
        assert dimension_group(make_photo(width_effective=None)) == (None, None)

    def test_group_by_display(self) -> None:
        photos = (
            make_photo("a.jpg", camera_make="Canon", camera_model="Canon EOS R5"),
            make_photo("b.jpg", camera_make="Nikon", camera_model="D850"),
            make_photo("c.jpg", camera_make="Canon", camera_model="EOS R5"),
        )
        groups = group_by_display(photos, camera_group)
        assert groups["canon eos r5"] == {
            "display": "Canon EOS R5",
            "files": ["a.jpg", "c.jpg"],
        }
        assert groups["nikon d850"]["files"] == ["b.jpg"]

    def test_format_group_details_sorts_by_count_then_label(self) -> None:
        groups = {
            "canon": {"display": "Canon", "files": ["a.jpg"]},
            "nikon": {"display": "Nikon", "files": ["b.jpg", "c.jpg"]},
        }
        assert format_group_details(groups) == ("Nikon (2)", "Canon (1)")


class TestBaseRule:
    def test_finding_applies_rule_defaults_and_recommendation(self) -> None:
        finding = DummyRule().finding("message", affected_files=("a.jpg",))
        assert finding.rule_id == "iso_high"
        assert finding.severity == Severity.ATTENTION
        assert finding.scope == Scope.PHOTO
        assert finding.affected_files == ("a.jpg",)
        assert finding.recommendation != ""

    def test_finding_accepts_explicit_empty_recommendation(self) -> None:
        assert DummyRule().finding("message", recommendation="").recommendation == ""

    def test_finding_overrides_severity_and_scope(self) -> None:
        finding = DummyRule().finding(
            "message", severity=Severity.PROBLEMATIQUE, scope=Scope.DATASET
        )
        assert finding.severity == Severity.PROBLEMATIQUE
        assert finding.scope == Scope.DATASET

    def test_finding_details_are_frozen(self) -> None:
        finding = DummyRule().finding("message", details={"a": [1]})
        assert isinstance(finding.details, MappingProxyType)
        assert finding.details["a"] == (1,)

    def test_analysis_config_reads_analysis_section(self) -> None:
        context = make_context(config={"analysis": {"high_iso_warning_from": 800}})
        assert DummyRule.analysis_config(context)["high_iso_warning_from"] == 800

    def test_photos_with_field_keeps_zero_but_drops_none(self) -> None:
        photos = (make_photo("a.jpg", iso=0), make_photo("b.jpg", iso=None))
        assert [p.relative_path for p in DummyRule.photos_with_field(photos, "iso")] == ["a.jpg"]
