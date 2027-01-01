"""Classe de base des règles et aides de groupement.

Une règle ne lit jamais le système de fichiers, ne modifie aucun objet reçu
et n'appelle aucune autre règle. ``mixed_equipment`` consulte les ``Finding``
déjà produits via ``context.findings``, sans jamais appeler d'autres règles.
"""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from core.models import (
    Finding,
    PhotoRecord,
    RuleContext,
    Scope,
    Severity,
    camera_display_label,
)
from rules.messages import recommendation_for, round_to


def normalize_text_key(text: str) -> str:
    return " ".join(text.split()).casefold()


def group_by_display(
    photos: Iterable[PhotoRecord],
    key_fn,
) -> dict[Any, dict[str, Any]]:
    """Groupe des photographies via ``key_fn(photo) -> (clé, libellé)``.

    Ignore les clés ``None``. Retourne
    ``{clé: {"display": premier libellé, "files": [relative_path, ...]}}``.
    """
    groups: dict[Any, dict[str, Any]] = {}
    for photo in photos:
        key, display = key_fn(photo)
        if key is None:
            continue
        group = groups.setdefault(key, {"display": display, "files": []})
        group["files"].append(photo.relative_path)
    return groups


def camera_group(photo: PhotoRecord) -> tuple[str | None, str | None]:
    """Clé et libellé d'appareil dérivés du libellé canonique.

    La clé distingue des boîtiers, pas des orthographes EXIF : avec le même
    Make, « Canon EOS 550D » et « EOS 550D » sont le même appareil. On
    normalise donc le libellé composé (marque non répétée) au lieu de la
    paire (Make, Model) brute, qui scindait un boîtier en deux groupes.
    """
    display = camera_display_label(photo.camera_make, photo.camera_model)
    if display is None:
        return None, None
    return normalize_text_key(display), display


#: Valeurs du tag EXIF Orientation impliquant une permutation des dimensions.
SWAP_ORIENTATION_TAGS = frozenset({5, 6, 7, 8})


def lens_group(photo: PhotoRecord) -> tuple[str | None, str | None]:
    if not photo.lens_model:
        return None, None
    key = normalize_text_key(photo.lens_model)
    if not key:
        return None, None
    return key, photo.lens_model


def focal_group(photo: PhotoRecord, rounding_mm: float) -> tuple[float | None, float]:
    focal = photo.focal_length_mm
    if focal is None or not math.isfinite(focal) or focal <= 0:
        return None, 0.0
    rounded = round_to(focal, rounding_mm)
    return rounded, rounded


def white_balance_group(photo: PhotoRecord) -> tuple[str | None, str | None]:
    """Clé et libellé de balance des blancs.

    La clé est normalisée (casse et espaces, comme pour les objectifs) afin
    que « Auto », « auto » et « AUTO » forment un seul groupe ; le libellé
    d'affichage conserve la valeur brute.
    """
    if not photo.white_balance:
        return None, None
    key = normalize_text_key(photo.white_balance)
    if not key:
        return None, None
    return key, photo.white_balance


def dimension_group(photo: PhotoRecord) -> tuple[tuple[int, int] | None, str | None]:
    if photo.width_effective is None or photo.height_effective is None:
        return None, None
    key = (photo.width_effective, photo.height_effective)
    return key, f"{key[0]}×{key[1]}"


def format_group_details(groups: Mapping[Any, Mapping[str, Any]]) -> tuple[str, ...]:
    """Formate chaque groupe en ``"<display> (<effectif>)"``.

    Attend les clés ``display`` et ``files`` ; trie par effectif
    décroissant puis ``str(display)`` croissant.
    """
    ordered = sorted(
        groups.items(), key=lambda item: (-len(item[1]["files"]), str(item[1]["display"]))
    )
    return tuple(
        f"{display} ({len(files)})" for _, group in ordered for display, files in [(group["display"], group["files"])]
    )


class BaseRule(ABC):
    """Base des règles : indépendantes, testables, sans accès disque."""

    #: Identifiant stable.
    rule_id: str = ""
    #: Portée par défaut : ``Scope.PHOTO`` ou ``Scope.DATASET``.
    scope: Scope = Scope.DATASET
    #: Niveau par défaut.
    severity: Severity = Severity.INFORMATION

    @abstractmethod
    def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
        """Évalue la règle ; retourne zéro ou plusieurs signalements."""

    def finding(
        self,
        message: str,
        details: Mapping[str, Any] | None = None,
        affected_files: Sequence[str] = (),
        recommendation: str | None = None,
        severity: Severity | None = None,
        scope: Scope | None = None,
    ) -> Finding:
        """Construit un ``Finding`` immuable pour cette règle.

        Utilise ``self.severity`` et ``self.scope`` par défaut (y compris si
        falsy), et ``recommendation_for(self.rule_id)`` si ``recommendation``
        vaut ``None``.
        """
        return Finding(
            rule_id=self.rule_id,
            severity=severity or self.severity,
            scope=scope or self.scope,
            message=message,
            details=dict(details or {}),
            affected_files=tuple(affected_files),
            recommendation=(
                recommendation
                if recommendation is not None
                else recommendation_for(self.rule_id)
            ),
        )

    @staticmethod
    def analysis_config(context: RuleContext) -> Mapping[str, Any]:
        return context.config.get("analysis", {})

    @staticmethod
    def photos_with_field(photos: Sequence[PhotoRecord], field: str) -> tuple[PhotoRecord, ...]:
        return tuple(p for p in photos if getattr(p, field) is not None)