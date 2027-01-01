"""Tests du catalogue de règles pour l'interface (rules.catalog)."""

from __future__ import annotations

from core.models import Severity
from rules.catalog import (
    RULE_CATALOG,
    RuleCategory,
    ordered_rule_ids,
    photo_findings_index,
    rule_category,
    rule_label,
)
from rules.registry import all_rules
from tests.factories import make_finding


def test_known_categories() -> None:
    assert rule_category("iso_high") == RuleCategory.PHOTO
    assert rule_category("duplicate_exact") == RuleCategory.SUBSET
    assert rule_category("camera_summary") == RuleCategory.PROFILE


def test_unknown_rule_defaults_to_subset() -> None:
    assert rule_category("future_rule") == RuleCategory.SUBSET
    assert rule_category("future_rule", default=RuleCategory.PHOTO) == RuleCategory.PHOTO


def test_labels_fall_back_to_identifier() -> None:
    assert rule_label("iso_high") == "ISO élevé"
    assert rule_label("future_rule") == "future_rule"


def test_flash_fired_is_a_photo_rule_with_french_label() -> None:
    assert rule_category("flash_fired") == RuleCategory.PHOTO
    assert rule_label("flash_fired") == "Flash déclenché"


def test_catalog_covers_every_registered_rule() -> None:
    rule_ids = {rule.rule_id for rule in all_rules()}
    assert rule_ids <= set(RULE_CATALOG)


def test_photo_findings_index_excludes_profile_findings() -> None:
    findings = (
        make_finding("iso_high", Severity.ATTENTION, ("a.jpg",)),
        make_finding("iso_high", Severity.AVERTISSEMENT, ("b.jpg",)),
        make_finding("camera_summary", Severity.INFORMATION, ("a.jpg", "b.jpg")),
        make_finding("burst_series", Severity.INFORMATION, ("a.jpg",)),
    )
    by_photo, rule_levels = photo_findings_index(findings)

    assert by_photo == {"a.jpg": ["iso_high", "burst_series"], "b.jpg": ["iso_high"]}
    assert rule_levels == {"iso_high": "avertissement", "burst_series": "information"}


def test_photo_findings_index_keeps_most_severe_level_per_rule() -> None:
    findings = (
        make_finding("iso_high", Severity.INFORMATION, ("a.jpg",)),
        make_finding("iso_high", Severity.PROBLEMATIQUE, ("a.jpg",)),
        make_finding("iso_high", Severity.ATTENTION, ("b.jpg",)),
    )
    _by_photo, rule_levels = photo_findings_index(findings)
    assert rule_levels == {"iso_high": "problematique"}


def test_photo_findings_index_accepts_empty_input() -> None:
    assert photo_findings_index(None) == ({}, {})
    assert photo_findings_index(()) == ({}, {})


def test_ordered_rule_ids_follows_catalog_then_alphabetical_unknowns() -> None:
    ordered = ordered_rule_ids(["iso_high", "custom-rule", "camera_summary", "aperture_high"])
    assert ordered == ["aperture_high", "iso_high", "camera_summary", "custom-rule"]
