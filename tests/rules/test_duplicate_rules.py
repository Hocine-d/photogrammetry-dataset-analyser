"""Tests de la règle de doublons exacts (rules.duplicate_rules)."""

from __future__ import annotations

from core.models import Severity
from rules.duplicate_rules import DuplicateExactRule
from tests.factories import make_context, make_photo


def test_detection_disabled_returns_nothing() -> None:
    photos = (
        make_photo("a.jpg", sha256_full="same"),
        make_photo("b.jpg", sha256_full="same"),
    )
    context = make_context(photos=photos, config={"analysis": {"detect_exact_duplicates": False}})
    assert DuplicateExactRule().evaluate(context) == ()


def test_one_finding_per_hash_group() -> None:
    photos = (
        make_photo("c.jpg", sha256_full="hash-2", size_bytes=30),
        make_photo("a.jpg", sha256_full="hash-1", size_bytes=10),
        make_photo("b.jpg", sha256_full="hash-1", size_bytes=10),
        make_photo("unique.jpg", sha256_full="hash-3"),
        make_photo("none.jpg"),
    )
    findings = DuplicateExactRule().evaluate(make_context(photos=photos))

    assert len(findings) == 1
    finding = findings[0]
    assert finding.severity == Severity.AVERTISSEMENT
    assert finding.affected_files == ("a.jpg", "b.jpg")
    assert finding.details["sha256_full"] == "hash-1"
    assert finding.details["size_bytes"] == 10
    assert finding.details["files"] == ("a.jpg", "b.jpg")


def test_groups_are_sorted_by_hash() -> None:
    photos = (
        make_photo("d.jpg", sha256_full="hash-z"),
        make_photo("c.jpg", sha256_full="hash-z"),
        make_photo("b.jpg", sha256_full="hash-a"),
        make_photo("a.jpg", sha256_full="hash-a"),
    )
    findings = DuplicateExactRule().evaluate(make_context(photos=photos))
    assert [f.details["sha256_full"] for f in findings] == ["hash-a", "hash-z"]


def test_no_duplicates_no_finding() -> None:
    photos = (
        make_photo("a.jpg", sha256_full="hash-1"),
        make_photo("b.jpg", sha256_full="hash-2"),
        make_photo("c.jpg"),
    )
    assert DuplicateExactRule().evaluate(make_context(photos=photos)) == ()
