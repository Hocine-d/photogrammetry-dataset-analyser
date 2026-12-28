"""Profil du dataset : regroupement des photographies par critère.

Module pur, sans Qt. Il sert à la fois à la vue « Profil » (effectifs par
groupe, ``build_groups``) et au filtre « groupe » du tableau (appartenance
d'une photographie à un groupe, ``group_key``) : les deux calculent la clé par
``_key_and_label``, donc les effectifs affichés sont exactement le nombre de
lignes obtenues en cliquant.

Les regroupements réutilisent les fonctions des règles (``camera_group``,
``lens_group``, ``focal_group``, ``dimension_group``, ``white_balance_group``)
avec la même normalisation (casse, espaces, arrondi de focale), donc les
effectifs coïncident avec les messages des constats ``multi_camera``,
``focal_variation``, etc. Une photographie sans la donnée est rangée dans le
groupe « Non renseigné » (clé ``None``), sauf pour ``gps``, dont l'absence a
sa propre clé.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from core.models import ORIENTATION_LABELS, GpsState, PhotoRecord
from rules.base_rule import (
    camera_group,
    dimension_group,
    focal_group,
    lens_group,
    white_balance_group,
)
from rules.messages import fr_mm

#: (identifiant du critère, titre de section), dans l'ordre d'affichage.
GROUP_KINDS: tuple[tuple[str, str], ...] = (
    ("camera", "Appareils"),
    ("lens", "Objectifs"),
    ("focal", "Focales"),
    ("dimensions", "Dimensions effectives"),
    ("orientation", "Orientations"),
    ("format", "Formats"),
    ("white_balance", "Balance des blancs"),
    ("gps", "Géolocalisation"),
)
KIND_TITLES: dict[str, str] = dict(GROUP_KINDS)
#: Libellés singuliers pour la pastille de filtre (« Objectif : RF24-105 »).
KIND_FILTER_LABELS: dict[str, str] = {
    "camera": "Appareil",
    "lens": "Objectif",
    "focal": "Focale",
    "dimensions": "Dimensions",
    "orientation": "Orientation",
    "format": "Format",
    "white_balance": "Balance des blancs",
    "gps": "GPS",
}

UNSPECIFIED_LABEL = "Non renseigné"
#: Arrondi des groupes de focale par défaut
#: (``analysis.focal_group_rounding_mm``).
DEFAULT_FOCAL_ROUNDING_MM = 0.1

_GPS_LABELS = {
    "usable": "Géolocalisées (exploitables)",
    "incomplete": "GPS incomplet",
    "absent": "Sans GPS",
}


def _key_and_label(
    photo: PhotoRecord, kind: str, focal_rounding_mm: float
) -> tuple[Any, str | None]:
    """Clé de groupe (``None`` = donnée absente) et libellé d'affichage."""
    key: Any
    if kind == "camera":
        return camera_group(photo)
    if kind == "lens":
        return lens_group(photo)
    if kind == "focal":
        key, shown = focal_group(photo, focal_rounding_mm)
        return key, (fr_mm(shown) if key is not None else None)
    if kind == "dimensions":
        return dimension_group(photo)
    if kind == "white_balance":
        return white_balance_group(photo)
    if kind == "orientation":
        if photo.orientation is None:
            return None, None
        value = photo.orientation.value
        return value, ORIENTATION_LABELS.get(value, value)
    if kind == "format":
        return (photo.format, photo.format) if photo.format else (None, None)
    if kind == "gps":
        if photo.has_gps:
            key = "usable"
        elif photo.gps_state == GpsState.INCOMPLETE:
            key = "incomplete"
        else:
            key = "absent"
        return key, _GPS_LABELS[key]
    raise ValueError(f"Critère de groupe inconnu : {kind!r}")


def group_key(
    photo: PhotoRecord, kind: str, focal_rounding_mm: float = DEFAULT_FOCAL_ROUNDING_MM
) -> Any:
    """Clé du groupe de ``photo`` pour ce critère.

    ``None`` si la donnée est absente (sauf ``gps``, qui a une clé dédiée) ;
    ``ValueError`` si ``kind`` est inconnu.
    """
    return _key_and_label(photo, kind, focal_rounding_mm)[0]


def has_summary_metadata(photo: PhotoRecord) -> bool:
    """Vrai si ``photo`` porte une métadonnée de synthèse lisible.

    Définition partagée par la carte « Métadonnées présentes » du tableau de
    bord et du rapport HTML : appareil (``camera_label``), focale ou date de
    prise de vue. Les coordonnées GPS et les valeurs d'exposition ne sont pas
    comptées ici ; la fiche « Équipement et exposition » du rapport couvre
    séparément ces dernières.
    """
    return bool(photo.camera_label or photo.focal_length_mm or photo.datetime_original)


def photo_groups(
    photo: PhotoRecord, focal_rounding_mm: float = DEFAULT_FOCAL_ROUNDING_MM
) -> tuple[tuple[str, Any, str], ...]:
    """Groupes d'une photographie : ``(critère, clé, libellé)`` pour chaque
    critère, dans l'ordre de ``GROUP_KINDS``.

    Le libellé vaut « Non renseigné » si la donnée est absente.
    """
    result = []
    for kind, _title in GROUP_KINDS:
        key, label = _key_and_label(photo, kind, focal_rounding_mm)
        result.append((kind, key, label if key is not None and label else UNSPECIFIED_LABEL))
    return tuple(result)


@dataclass(frozen=True, slots=True)
class ProfileGroup:
    kind: str
    #: Clé d'appartenance (voir ``group_key``) ; ``None`` = « Non renseigné ».
    key: Any
    label: str
    count: int
    #: Part du dataset, entre 0 et 1.
    share: float


def build_groups(
    photos: Iterable[PhotoRecord], focal_rounding_mm: float = DEFAULT_FOCAL_ROUNDING_MM
) -> dict[str, tuple[ProfileGroup, ...]]:
    """Groupes par critère (indexés par identifiant de critère), triés par
    effectif décroissant puis libellé ; « Non renseigné » en dernier.
    """
    photos = tuple(photos)
    total = len(photos)
    result: dict[str, tuple[ProfileGroup, ...]] = {}
    for kind, _title in GROUP_KINDS:
        counts: dict[Any, int] = {}
        labels: dict[Any, str] = {}
        for photo in photos:
            key, label = _key_and_label(photo, kind, focal_rounding_mm)
            counts[key] = counts.get(key, 0) + 1
            if key is not None and label:
                labels.setdefault(key, label)
        groups = [
            ProfileGroup(
                kind=kind,
                key=key,
                label=labels.get(key, UNSPECIFIED_LABEL),
                count=count,
                share=count / total if total else 0.0,
            )
            for key, count in counts.items()
        ]
        groups.sort(key=lambda g: (g.key is None, -g.count, g.label))
        result[kind] = tuple(groups)
    return result
