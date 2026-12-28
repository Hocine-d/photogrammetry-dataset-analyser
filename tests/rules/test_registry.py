"""Tests du registre des règles (rules.registry)."""

from __future__ import annotations

from core.models import Scope
from rules.catalog import RULE_CATALOG
from rules.messages import MESSAGES
from rules.registry import DATASET_RULES, PHOTO_RULES, all_rules, rule_by_id


def test_all_rules_is_photo_then_dataset() -> None:
    assert all_rules() == PHOTO_RULES + DATASET_RULES


def test_rule_ids_are_unique_and_non_empty() -> None:
    rule_ids = [rule.rule_id for rule in all_rules()]
    assert all(rule_ids)
    assert len(rule_ids) == len(set(rule_ids))


def test_scopes_match_registry_sections() -> None:
    assert all(rule.scope == Scope.PHOTO for rule in PHOTO_RULES)
    assert all(rule.scope == Scope.DATASET for rule in DATASET_RULES)


def test_every_rule_has_a_catalog_entry_and_messages() -> None:
    rule_ids = {rule.rule_id for rule in all_rules()}
    assert rule_ids <= set(RULE_CATALOG)
    assert rule_ids <= set(MESSAGES)


def test_mixed_equipment_runs_after_its_dependencies() -> None:
    ids = [rule.rule_id for rule in all_rules()]
    assert ids.index("mixed_equipment") > ids.index("multi_camera")
    assert ids.index("mixed_equipment") > ids.index("focal_variation")


def test_rule_by_id() -> None:
    rule = rule_by_id("multi_lens")
    assert rule is not None
    assert rule.rule_id == "multi_lens"
    assert rule_by_id("unknown_rule") is None
