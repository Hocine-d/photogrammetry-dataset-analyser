"""Catalogue des règles : catégorie d'affichage et libellé français.

Le classement repose sur l'usage attendu dans l'interface, et non sur la
portée technique (``Scope``) :

- ``PHOTO``   : anomalie propre à une photographie ;
- ``SUBSET``  : constat de lot ciblant un sous-ensemble de fichiers ;
- ``PROFILE`` : constat descriptif du dataset entier (appareils,
  focales, formats, couverture GPS…), exclu de ``photo_findings_index``
  afin de ne pas noyer les vraies anomalies, et destiné aux filtres
  d'attributs plutôt qu'au filtre par règle.

Classement statique, volontairement non déduit du nombre de photos
affectées (trompeur sur un petit dataset ou quand toutes les photos ont
un ISO élevé). L'ordre d'insertion de ``RULE_CATALOG`` est conservé par
``ordered_rule_ids``. Module pur : aucun import Qt.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any

from core.models import SEVERITY_ORDER


class RuleCategory(str, Enum):
    """Catégorie d'affichage d'une règle."""

    PHOTO = "photo"
    SUBSET = "subset"
    PROFILE = "profile"


@dataclass(frozen=True, slots=True)
class RuleInfo:
    category: RuleCategory
    label: str


def _entries(category: RuleCategory, **labels: str) -> dict[str, RuleInfo]:
    return {rule_id: RuleInfo(category, label) for rule_id, label in labels.items()}


RULE_CATALOG: Mapping[str, RuleInfo] = MappingProxyType(
    {
        # --- anomalies propres à une photographie ---------------------
        **_entries(
            RuleCategory.PHOTO,
            unreadable_file="Fichier illisible",
            exif_warning="Avertissement EXIF",
            gps_incomplete="GPS incomplet",
            aperture_high="Ouverture très fermée",
            iso_high="ISO élevé",
            slow_shutter="Vitesse lente",
            flash_fired="Flash déclenché",
        ),
        # --- constats de lot ciblant un sous-ensemble de fichiers -----
        **_entries(
            RuleCategory.SUBSET,
            metadata_only_files="Lisible en métadonnées seulement",
            exif_analysis_incomplete="Analyse EXIF incomplète",
            exif_coverage="Champs EXIF clés manquants",
            duplicate_exact="Doublon binaire exact",
            burst_series="Série en rafale",
            close_captures="Prises de vue rapprochées",
        ),
        # --- profil du dataset (exclus de photo_findings_index) -------
        **_entries(
            RuleCategory.PROFILE,
            camera_summary="Appareils identifiés",
            multi_camera="Plusieurs appareils",
            multi_lens="Plusieurs objectifs",
            focal_variation="Variation de focale",
            mixed_equipment="Équipement mixte",
            mixed_orientation="Orientations mêlées",
            dimension_variation="Dimensions variables",
            white_balance_variation="Balance des blancs variable",
            exposure_distribution="Distribution de l'exposition",
            format_mix="Formats mêlés",
            gps_coverage="Couverture GPS",
            capture_span="Plage d'acquisition",
            time_regularity="Régularité d'acquisition",
            ignored_files="Fichiers ignorés",
        ),
    }
)


def rule_category(
    rule_id: str, default: RuleCategory = RuleCategory.SUBSET
) -> RuleCategory:
    """Retourne la catégorie associée à ``rule_id`` (ou ``default``).

    Par défaut ``RuleCategory.SUBSET``, afin qu'une règle absente du
    catalogue (ou ajoutée ultérieurement) ne soit pas ignorée par
    ``photo_findings_index``.
    """
    info = RULE_CATALOG.get(rule_id)
    return info.category if info is not None else default


def rule_label(rule_id: str) -> str:
    """Libellé français ; l'identifiant technique à défaut."""
    info = RULE_CATALOG.get(rule_id)
    return info.label if info is not None else rule_id


def photo_findings_index(
    findings: Iterable[Any] | None,
) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Indexe les constats par photographie, hors catégorie ``PROFILE``.

    Retourne ``(rule_ids_par_photo, niveau_par_rule_id)``. Pour une même
    règle, retient la sévérité la plus grave selon ``SEVERITY_ORDER``
    (même si ``affected_files`` est vide). Les listes par photo ne sont
    pas dédoublonnées.
    """
    findings_by_photo: dict[str, list[str]] = {}
    rule_levels: dict[str, str] = {}
    for finding in findings or ():
        if rule_category(finding.rule_id) is RuleCategory.PROFILE:
            continue
        severity = finding.severity.value
        known = rule_levels.get(finding.rule_id)
        if known is None or SEVERITY_ORDER.index(severity) < SEVERITY_ORDER.index(known):
            rule_levels[finding.rule_id] = severity
        for path in finding.affected_files:
            findings_by_photo.setdefault(path, []).append(finding.rule_id)
    return findings_by_photo, rule_levels


def ordered_rule_ids(rule_ids: Iterable[str]) -> list[str]:
    """Ordre du catalogue puis tri lexicographique des inconnus, sans doublon."""
    present = set(rule_ids)
    known = [rule_id for rule_id in RULE_CATALOG if rule_id in present]
    unknown = sorted(present - set(RULE_CATALOG))
    return known + unknown