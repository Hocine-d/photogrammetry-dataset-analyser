"""Registre ordonné des règles.

Ordre d'exécution : règles de portée « photo » (``PHOTO_RULES``),
puis règles de portée « dataset » (``DATASET_RULES``) dans l'ordre
d'enregistrement ci-dessous.

``MixedEquipmentRule`` doit être enregistrée après ``MultiCameraRule`` et
``FocalVariationRule`` : elle se déclenche sur la présence de leurs ``Finding``
dans ``context.findings``, sans recalculer leurs conditions.
"""

from __future__ import annotations

from rules.base_rule import BaseRule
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
from rules.duplicate_rules import DuplicateExactRule
from rules.image_rules import (
    ApertureHighRule,
    ExifWarningRule,
    FlashFiredRule,
    GpsIncompleteRule,
    IsoHighRule,
    SlowShutterRule,
    UnreadableFileRule,
)

#: Règles de portée « photo ».
PHOTO_RULES: tuple[BaseRule, ...] = (
    UnreadableFileRule(),
    ExifWarningRule(),
    ApertureHighRule(),
    IsoHighRule(),
    SlowShutterRule(),
    GpsIncompleteRule(),
    FlashFiredRule(),
)

#: Règles de portée « dataset ».
DATASET_RULES: tuple[BaseRule, ...] = (
    MetadataOnlyFilesRule(),
    ExifAnalysisIncompleteRule(),
    ExifCoverageRule(),
    FormatMixRule(),
    CameraSummaryRule(),
    MultiCameraRule(),
    MultiLensRule(),
    FocalVariationRule(),
    MixedEquipmentRule(),  # doit rester après MultiCameraRule et FocalVariationRule
    MixedOrientationRule(),
    DimensionVariationRule(),
    ExposureDistributionRule(),
    WhiteBalanceVariationRule(),
    GpsCoverageRule(),
    CaptureSpanRule(),
    CloseCapturesRule(),
    BurstSeriesRule(),
    TimeRegularityRule(),
    DuplicateExactRule(),
    IgnoredFilesRule(),
)


def all_rules() -> tuple[BaseRule, ...]:
    """Toutes les règles, dans l'ordre d'exécution (photo puis dataset)."""
    return PHOTO_RULES + DATASET_RULES


def rule_by_id(rule_id: str) -> BaseRule | None:
    """Première règle dont ``rule_id`` correspond, ``None`` si absente."""
    for rule in all_rules():
        if rule.rule_id == rule_id:
            return rule
    return None
