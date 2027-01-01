"""Génération des rapports exportables.

Ce module orchestre l'export et fournit les paragraphes narratifs du
tableau de bord. Il produit, dans un même dossier :

- un rapport HTML autonome (CSS et JavaScript en ligne, aucune ressource
  externe), dont le rendu est dans ``services.report_html`` (tableau de
  bord, signalements des photographies, profil du dataset, chronologie,
  table filtrable) ;
- un JSON de traçabilité, sérialisé par ``core.report_serialization``,
  optionnel ;
- un inventaire CSV image par image, optionnel.

Les coordonnées GPS sont exclues de tous les exports : aucun CSV de
géolocalisation n'est produit, et l'inventaire ne porte que le booléen
``has_gps``.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import math
import os
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, TypeGuard

from core.durable_io import fsync_directory
from core.models import DatasetReport, PhotoStatus
from core.report_serialization import report_to_json
from core.time_range import format_time_sessions_prose_sections
from rules.base_rule import camera_group, group_by_display, normalize_text_key
from rules.messages import (
    fr_aperture,
    fr_mm,
    fr_shutter,
    round_to,
)
from rules.profile import DEFAULT_FOCAL_ROUNDING_MM
from services.file_operations import ensure_directory, extended_path
from services.report_html import render_html_report

LOGGER = logging.getLogger(__name__)

#: Espace libre minimal avant export (100 × 1024² octets) ; en dessous,
#: ``check_free_space`` journalise un avertissement.
MIN_FREE_SPACE_BYTES = 100 * 1024 * 1024

#: Longueur maximale du nom de dataset assaini utilisé dans les noms de fichiers.
_MAX_DATASET_FILENAME_LEN = 100

#: Colonnes de l'inventaire CSV : en-tête, et ordre des valeurs écrites
#: par ``build_inventory_csv``.
INVENTORY_COLUMNS = (
    "relative_path", "filename", "size_bytes", "format", "width_raw", "height_raw",
    "width_effective", "height_effective", "orientation", "read_result", "read_error",
    "integrity_fingerprint", "quick_hash", "sha256_full", "camera_make", "camera_model",
    "lens_model", "focal_length_mm", "focal_length_35mm", "aperture_f", "iso",
    "exposure_time_s", "datetime_original", "has_gps", "white_balance",
    "flash_fired", "status", "findings",
)


@dataclass(frozen=True, slots=True)
class ExportResult:
    """Fichiers produits par un export.

    ``json_file`` et ``inventory_file`` valent ``None`` si le JSON ou
    l'inventaire ne sont pas produits. ``total_rows`` est le nombre de
    photographies du rapport ; ``truncated_rows`` vaut
    ``min(total_rows, max_rows)``, soit la taille plafonnée de la table
    HTML : ce n'est pas le nombre de lignes retirées.
    """

    html_file: Path
    json_file: Path | None
    inventory_file: Path | None
    truncated_rows: int
    total_rows: int


def _is_positive_finite(value: Any) -> TypeGuard[float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def _is_positive_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _non_empty_text(value: str | None) -> bool:
    return bool(value and value.strip())


def _resolve_focal_rounding(report: DatasetReport) -> float:
    analysis_cfg = report.analysis_config.get("analysis") if isinstance(report.analysis_config, Mapping) else None
    raw = (analysis_cfg if isinstance(analysis_cfg, Mapping) else {}).get(
        "focal_group_rounding_mm", DEFAULT_FOCAL_ROUNDING_MM
    )
    if isinstance(raw, bool):
        return DEFAULT_FOCAL_ROUNDING_MM
    try:
        rounding = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_FOCAL_ROUNDING_MM
    if not math.isfinite(rounding) or rounding <= 0:
        return DEFAULT_FOCAL_ROUNDING_MM
    return rounding


def _sanitize_name(name: str) -> str:
    """Assainit un nom pour un nom de fichier Windows.

    Remplace les caractères interdits (``\\ / : * ? " < > |``) et les
    caractères de contrôle (``ord < 32`` ou ``127``) par ``_``, retire
    les blancs de début et de fin, puis les points et espaces finaux,
    borne la longueur et retourne ``"dataset"`` si le résultat est vide.
    """
    forbidden = set(r'\/:*?"<>|')
    cleaned = "".join(
        "_" if (ch in forbidden or ord(ch) < 32 or ord(ch) == 127) else ch
        for ch in name
    ).strip().rstrip(". ")
    if len(cleaned) > _MAX_DATASET_FILENAME_LEN:
        cleaned = cleaned[:_MAX_DATASET_FILENAME_LEN].rstrip(". ")
    return cleaned or "dataset"


def _file_timestamp() -> str:
    """Horodatage local à la seconde, ``YYYY-MM-DD_HHhMMmSSs``.

    Compatible avec les noms de fichiers Windows (``:`` interdit) et
    triable lexicographiquement dans l'ordre chronologique (champs à
    largeur fixe).
    """
    return datetime.now().strftime("%Y-%m-%d_%Hh%Mm%Ss")


def check_free_space(directory: Path) -> bool:
    """Vérifie l'espace libre ; avertit sans bloquer.

    Retourne Vrai si l'espace libre atteint ``MIN_FREE_SPACE_BYTES`` ou
    s'il ne peut pas être mesuré (``OSError``, sans avertissement) ;
    sinon journalise un avertissement et retourne Faux.
    ``export_bundle`` ignore ce résultat.
    """
    try:
        usage = shutil.disk_usage(extended_path(directory))
    except (OSError, ValueError):
        return True
    if usage.free < MIN_FREE_SPACE_BYTES:
        LOGGER.warning(
            "Espace disque faible dans %s : %.0f Mo libres (seuil 100 Mo)",
            directory, usage.free / (1024 * 1024),
        )
        return False
    return True


# ---------------------------------------------------------------------------
# Narratifs du tableau de bord — paragraphes narratifs.
# ---------------------------------------------------------------------------


def narrative_paragraph_1(
    report: DatasetReport,
    statuses: Mapping[str, str],
    *,
    today: date | None = None,
) -> str:
    """Paragraphe « sessions temporelles », suivi du nombre de rejets.

    Les phrases temporelles viennent de
    ``core.time_range.format_time_sessions_prose_sections()`` : premier
    groupe pour les sessions/la plage (ou ``Fuseaux mixtes``), second groupe
    pour les autres sessions non détaillées, les photographies sans date et
    les dates suspectes. Le titre ``Plage temporelle`` introduit toujours le
    paragraphe : chaque phrase de session ou de complément sans session
    (dates toutes suspectes) est indentée de quatre espaces ; sans aucune
    date, la ligne indentée est ``Aucune information temporelle disponible.``
    et le résumé des rejets reste sur une ligne suivante non indentée.
    """
    main, complements = format_time_sessions_prose_sections(
        report.photos, today=today
    )
    tail = list(complements)
    rejected = sum(1 for status in statuses.values() if status == PhotoStatus.REJECTED.value)
    if rejected == 1:
        tail.append("1 photo est rejetée.")
    elif rejected > 1:
        tail.append(f"{rejected} photos sont rejetées.")
    tail_text = " ".join(tail)
    lines = ["Plage temporelle"]
    if main:
        lines.extend(f"    {sentence}" for sentence in main)
        body = "\n".join(lines)
        if tail_text:
            body += "\n" + tail_text
        return body
    if complements:
        lines.extend(f"    {sentence}" for sentence in complements)
    else:
        lines.append("    Aucune information temporelle disponible.")
    if rejected:
        lines.append(" ".join(tail[len(complements):]))
    return "\n".join(lines)


def _fmt_focal(value: float) -> str:
    """Focale formatée en millimètres (``fr_mm``)."""
    return fr_mm(value)


def _coverage_phrase(count: int, total: int) -> str:
    """Couverture d'une clause : « N photographies renseignées sur M ».

    Retourne une chaîne vide quand toutes les photographies sont
    renseignées, afin de réserver les formulations universelles au cas
    100 % renseigné.
    """
    if count >= total:
        return ""
    noun = "photographie renseignée" if count == 1 else "photographies renseignées"
    return f"{count} {noun} sur {total}"


def narrative_paragraph_2(report: DatasetReport) -> str | None:
    """Paragraphe « équipement et exposition » ; ``None`` sans clause.

    Clauses séparées par « ; » : modèles de caméra, objectifs et
    focales, ouvertures, sensibilités, vitesses d'obturation. Les
    valeurs nulles, vides ou non finies sont ignorées. Chaque clause est
    calculée sur son propre sous-ensemble renseigné et affiche sa
    couverture (``N photographies renseignées sur M``) dès qu'elle ne
    couvre pas toutes les photographies ; les formulations universelles
    (« a été utilisé », « toutes les photographies ») sont réservées au
    cas 100 % renseigné. Les focales sont arrondies à
    ``analysis.focal_group_rounding_mm`` (0,1 par défaut) puis
    dédoublonnées. Les objectifs ne sont cités que si au moins une
    focale est renseignée ; leurs focales ne sont rattachées aux
    objectifs que lorsqu'elles proviennent toutes de photographies dont
    l'objectif est connu. Pour l'ouverture, l'ISO et la vitesse, la
    forme singulière ne sert que s'il n'y a qu'une photographie
    renseignée ; sinon, plage du minimum au maximum, ou formulation
    « une seule … est partagée par les N photographies renseignées sur
    M » quand les valeurs sont égales et la couverture partielle
    (``report_html`` reformule la plage égale d'une couverture complète
    en « une seule … est partagée par toutes les photographies »). Si
    certaines photographies n'ont aucune métadonnée d'équipement ou
    d'exposition, la phrase est précédée d'une mention « Sur les M
    photographies analysées, N disposent de métadonnées d'équipement ou
    d'exposition exploitables. » (total et nombre de photographies
    renseignées). Retourne
    ``None`` si aucune photographie n'en a, ou si aucune clause ne peut
    être formée (par exemple un objectif sans focale).
    """
    photos = report.photos
    total = len(photos)
    with_camera = [p for p in photos if _non_empty_text(p.camera_make) or _non_empty_text(p.camera_model)]
    with_lens = [p for p in photos if _non_empty_text(p.lens_model)]

    described = [
        p for p in photos
        if (
            _non_empty_text(p.camera_make)
            or _non_empty_text(p.camera_model)
            or _non_empty_text(p.lens_model)
            or _is_positive_finite(p.focal_length_mm)
            or _is_positive_finite(p.aperture_f)
            or _is_positive_int(p.iso)
            or _is_positive_finite(p.exposure_time_s)
        )
    ]

    if not described:
        return None

    clauses: list[str] = []
    camera_groups = group_by_display(with_camera, camera_group)
    camera_coverage = _coverage_phrase(len(with_camera), total)

    if len(camera_groups) == 1:
        display = next(iter(camera_groups.values()))["display"]
        if camera_coverage:
            clauses.append(
                f"Un seul modèle de caméra renseigné ({camera_coverage})\u00a0: le {display}"
            )
        else:
            clauses.append(f"Un seul modèle de caméra a été utilisé\u00a0: le {display}")
    elif len(camera_groups) >= 2:
        displays = [g["display"] for g in camera_groups.values()]
        if camera_coverage:
            clauses.append(
                f"{len(camera_groups)} modèles de caméra renseignés ({camera_coverage})\u00a0: "
                + ", ".join(displays)
            )
        else:
            clauses.append(
                f"{len(camera_groups)} modèles de caméra ont été utilisés\u00a0: "
                + ", ".join(displays)
            )

    rounding = _resolve_focal_rounding(report)
    focal_count = sum(1 for p in photos if _is_positive_finite(p.focal_length_mm))
    focal_values = sorted(
        {
            round_to(focal, rounding)
            for p in photos
            if _is_positive_finite(focal := p.focal_length_mm)
        }
    )
    lens_focal_count = sum(1 for p in with_lens if _is_positive_finite(p.focal_length_mm))
    lens_focal_values = sorted(
        {
            round_to(focal, rounding)
            for p in with_lens
            if _is_positive_finite(focal := p.focal_length_mm)
        }
    )

    def _clean_lens_group(photo):
        cleaned = (photo.lens_model or "").strip()
        if not cleaned:
            return None, None
        return normalize_text_key(cleaned), cleaned

    lens_groups = group_by_display(with_lens, _clean_lens_group)

    def _focal_clause() -> str:
        coverage = _coverage_phrase(focal_count, total)
        if len(focal_values) == 1:
            text = f"une seule focale observée ({_fmt_focal(focal_values[0])}"
            return text + (f" ; {coverage})" if coverage else ")")
        text = (
            f"focales de {_fmt_focal(focal_values[0])} "
            f"à {_fmt_focal(focal_values[-1])}"
        )
        return text + (f" ({coverage})" if coverage else "")

    emit_focal_clause = False
    if lens_groups and focal_count:
        lens_coverage = _coverage_phrase(len(with_lens), total)
        if len(lens_groups) == 1:
            lens_base = "avec un seul objectif" + (
                f" renseigné ({lens_coverage})" if lens_coverage else ""
            )
        else:
            lens_base = f"avec {len(lens_groups)} objectifs" + (
                f" renseignés ({lens_coverage})" if lens_coverage else ""
            )
        attach_focal = (
            bool(lens_focal_values)
            and lens_focal_count == len(with_lens)
            and focal_count == len(with_lens)
        )
        if attach_focal:
            if len(lens_focal_values) == 1:
                focal_text = f"à la focale de {_fmt_focal(lens_focal_values[0])}"
                if len(lens_groups) > 1:
                    focal_text = "tous " + focal_text
            else:
                focal_text = (
                    f"focales de {_fmt_focal(lens_focal_values[0])} "
                    f"à {_fmt_focal(lens_focal_values[-1])}"
                )
            lens_clause = f"{lens_base}, {focal_text}"
        else:
            lens_clause = lens_base
            emit_focal_clause = True
        # L'objectif prolonge la clause de caméra si elle existe.
        if clauses:
            clauses[0] = clauses[0] + ", " + lens_clause
        else:
            clauses.append(lens_clause)
    elif not lens_groups and focal_count:
        emit_focal_clause = True

    if emit_focal_clause and focal_values:
        clauses.append(_focal_clause())

    aperture_values = sorted(
        aperture
        for p in photos
        if _is_positive_finite(aperture := p.aperture_f)
    )
    aperture_count = len(aperture_values)
    if aperture_count:
        coverage = _coverage_phrase(aperture_count, total)
        if aperture_count == 1:
            clause = f"l'ouverture est de {fr_aperture(aperture_values[0])}"
            if coverage:
                clause += f" ({coverage})"
        else:
            low = fr_aperture(aperture_values[0])
            high = fr_aperture(aperture_values[-1])
            if low == high and coverage:
                clause = f"une seule ouverture {low} est partagée par les {coverage}"
            else:
                clause = f"les ouvertures s'échelonnent de {low} à {high}"
                if coverage:
                    clause += f" ({coverage})"
        clauses.append(clause)

    iso_values = sorted(
        iso for p in photos if _is_positive_int(iso := p.iso)
    )
    iso_count = len(iso_values)
    if iso_count:
        coverage = _coverage_phrase(iso_count, total)
        if iso_count == 1:
            clause = f"la sensibilité est de {iso_values[0]}\u00a0ISO"
            if coverage:
                clause += f" ({coverage})"
        elif iso_values[0] == iso_values[-1] and coverage:
            clause = (
                f"une seule sensibilité {iso_values[0]}\u00a0ISO est partagée par les {coverage}"
            )
        else:
            clause = (
                f"les sensibilités s'échelonnent de {iso_values[0]} "
                f"à {iso_values[-1]}\u00a0ISO"
            )
            if coverage:
                clause += f" ({coverage})"
        clauses.append(clause)

    exposure_values = sorted(
        exposure
        for p in photos
        if _is_positive_finite(exposure := p.exposure_time_s)
    )
    exposure_count = len(exposure_values)
    if exposure_count:
        coverage = _coverage_phrase(exposure_count, total)
        if exposure_count == 1:
            clause = f"la vitesse d'obturation est de {fr_shutter(exposure_values[0])}"
            if coverage:
                clause += f" ({coverage})"
        else:
            low = fr_shutter(exposure_values[0])
            high = fr_shutter(exposure_values[-1])
            if low == high and coverage:
                clause = f"une seule vitesse d'obturation {low} est partagée par les {coverage}"
            else:
                clause = f"les vitesses d'obturation s'échelonnent de {low} à {high}"
                if coverage:
                    clause += f" ({coverage})"
        clauses.append(clause)

    if not clauses:
        return None

    # Clauses séparées par « ; » (espace insécable avant le « ; »).
    sentence = "\u00a0; ".join(clauses) + "."
    if len(described) < total:
        verb = "dispose" if len(described) == 1 else "disposent"
        return (
            f"Sur les {total} photographies analysées, {len(described)} {verb} de "
            f"métadonnées d'équipement ou d'exposition exploitables. {sentence}"
        )
    return sentence


@dataclass(frozen=True, slots=True)
class EquipmentFact:
    """Une ligne de la fiche structurée « Équipement et exposition »."""

    label: str
    value: str
    covered: int
    total: int


@dataclass(frozen=True, slots=True)
class EquipmentFacts:
    """Données structurées de la fiche équipement/exposition du rapport HTML."""

    described: int
    total: int
    equipment: tuple[EquipmentFact, ...]
    exposure: tuple[EquipmentFact, ...]


def equipment_facts(report: DatasetReport) -> EquipmentFacts | None:
    """Construit les lignes de la fiche équipement/exposition.

    Regroupe les faits par famille (appareils, objectifs, focales d'un côté ;
    ouvertures, sensibilités, vitesses de l'autre), chacun avec son effectif
    renseigné et le total des photographies. Retourne ``None`` si aucune
    métadonnée d'équipement ou d'exposition exploitable n'existe. Les règles
    de validation numérique sont les mêmes que celles de
    :func:`narrative_paragraph_2`.
    """
    photos = report.photos
    total = len(photos)
    if total == 0:
        return None
    described = sum(
        1
        for photo in photos
        if (
            _non_empty_text(photo.camera_make)
            or _non_empty_text(photo.camera_model)
            or _non_empty_text(photo.lens_model)
            or _is_positive_finite(photo.focal_length_mm)
            or _is_positive_finite(photo.aperture_f)
            or _is_positive_int(photo.iso)
            or _is_positive_finite(photo.exposure_time_s)
        )
    )
    if described == 0:
        return None

    equipment: list[EquipmentFact] = []
    exposure: list[EquipmentFact] = []

    with_camera = [
        photo
        for photo in photos
        if _non_empty_text(photo.camera_make) or _non_empty_text(photo.camera_model)
    ]
    if with_camera:
        camera_groups = group_by_display(with_camera, camera_group)
        displays = [group["display"] for group in camera_groups.values()]
        if displays:
            equipment.append(
                EquipmentFact(
                    label="Appareil" if len(displays) == 1 else "Appareils",
                    value=" · ".join(displays),
                    covered=len(with_camera),
                    total=total,
                )
            )

    with_lens = [photo for photo in photos if _non_empty_text(photo.lens_model)]
    if with_lens:
        lens_keys = {
            normalize_text_key((photo.lens_model or "").strip())
            for photo in with_lens
        }
        lens_count = len(lens_keys)
        if lens_count:
            equipment.append(
                EquipmentFact(
                    label="Objectif" if lens_count == 1 else "Objectifs",
                    value=(
                        "un seul objectif renseigné"
                        if lens_count == 1
                        else f"{lens_count} objectifs renseignés"
                    ),
                    covered=len(with_lens),
                    total=total,
                )
            )

    rounding = _resolve_focal_rounding(report)
    focal_count = 0
    focal_values_set: set[float] = set()
    for photo in photos:
        focal = photo.focal_length_mm
        if _is_positive_finite(focal):
            focal_count += 1
            focal_values_set.add(round_to(float(focal), rounding))
    focal_values = sorted(focal_values_set)
    if focal_values:
        equipment.append(
            EquipmentFact(
                label="Focale" if len(focal_values) == 1 else "Focales",
                value=(
                    fr_mm(focal_values[0])
                    if len(focal_values) == 1
                    else f"{fr_mm(focal_values[0])} → {fr_mm(focal_values[-1])}"
                ),
                covered=focal_count,
                total=total,
            )
        )

    aperture_values = sorted(
        float(photo.aperture_f)
        for photo in photos
        if _is_positive_finite(photo.aperture_f)
    )
    if aperture_values:
        low = fr_aperture(aperture_values[0])
        high = fr_aperture(aperture_values[-1])
        exposure.append(
            EquipmentFact(
                label="Ouverture" if low == high else "Ouvertures",
                value=low if low == high else f"{low} → {high}",
                covered=len(aperture_values),
                total=total,
            )
        )

    iso_values = sorted(
        int(photo.iso) for photo in photos if _is_positive_int(photo.iso)
    )
    if iso_values:
        iso_low, iso_high = iso_values[0], iso_values[-1]
        exposure.append(
            EquipmentFact(
                label="Sensibilité" if iso_low == iso_high else "Sensibilités",
                value=(
                    f"{iso_low}\u00a0ISO"
                    if iso_low == iso_high
                    else f"{iso_low}\u00a0ISO → {iso_high}\u00a0ISO"
                ),
                covered=len(iso_values),
                total=total,
            )
        )

    shutter_values = sorted(
        float(photo.exposure_time_s)
        for photo in photos
        if _is_positive_finite(photo.exposure_time_s)
    )
    if shutter_values:
        low = fr_shutter(shutter_values[0])
        high = fr_shutter(shutter_values[-1])
        exposure.append(
            EquipmentFact(
                label="Vitesse" if low == high else "Vitesses",
                value=low if low == high else f"{low} → {high}",
                covered=len(shutter_values),
                total=total,
            )
        )

    if not equipment and not exposure:
        return None
    return EquipmentFacts(
        described=described,
        total=total,
        equipment=tuple(equipment),
        exposure=tuple(exposure),
    )


# ---------------------------------------------------------------------------
# Rapport HTML : le rendu est dans services.report_html.
# ---------------------------------------------------------------------------


def build_html_report(
    report: DatasetReport,
    statuses: Mapping[str, str],
    max_rows: int = 1000,
    *,
    preparation_applied: bool = False,
) -> str:
    """Construit le rapport HTML autonome.

    Le paragraphe narratif temporel (sessions) et la fiche structurée
    équipement/exposition alimentent le rapport : le paragraphe
    « Plage temporelle » est rendu dans les détails de la carte du tableau
    de bord, le bloc « Information d'exposition » sous les cartes du
    tableau de bord ; ``narrative_paragraph_1()`` pour les dates,
    ``equipment_facts()`` pour les métadonnées matérielles et d'exposition.
    Le rendu est délégué à ``render_html_report``, appelé sans coordonnées
    GPS ; la table y est plafonnée à ``max_rows`` lignes, triées par niveau
    décroissant, avec un bandeau explicite en cas de troncature.
    ``preparation_applied`` contrôle la note de fin de rapport : absente si
    la préparation a été appliquée, sinon elle rappelle que le rapport est
    un instantané du tri.
    """
    narratives = [narrative_paragraph_1(report, statuses)]
    return render_html_report(
        report,
        statuses,
        False,
        max_rows,
        [n for n in narratives if n],
        equipment_facts=equipment_facts(report),
        preparation_applied=preparation_applied,
    )


# ---------------------------------------------------------------------------
# Exports CSV.
# ---------------------------------------------------------------------------


def _csv_bytes(header: Sequence[str], rows: Sequence[Sequence[str]], with_bom: bool) -> bytes:
    """Sérialise un CSV en UTF-8, avec ou sans BOM.

    Guillemets minimaux (``QUOTE_MINIMAL``) et fins de ligne CRLF,
    conformément à la RFC 4180.
    """
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    writer.writerow(header)
    writer.writerows(rows)
    data = buffer.getvalue().encode("utf-8")
    if with_bom:
        return b"\xef\xbb\xbf" + data
    return data


def build_inventory_csv(report: DatasetReport, statuses: Mapping[str, str]) -> bytes:
    """Inventaire CSV image par image, en UTF-8 avec BOM.

    Une ligne par photographie de ``report.photos``, dans l'ordre de
    ``INVENTORY_COLUMNS``. ``status`` vient de ``statuses``
    (``to_review`` si absent) ; ``findings`` liste, séparés par « ; » et
    sans doublon, les ``rule_id`` de tous les constats dont
    ``affected_files`` contient la photographie. Les coordonnées GPS
    sont exclues : seul le booléen ``has_gps`` (``true``/``false``) est
    écrit. Les nombres ont un point décimal, la date une forme ISO 8601.
    """
    findings_by_photo: dict[str, dict[str, None]] = {}
    for finding in report.findings:
        for path in finding.affected_files:
            findings_by_photo.setdefault(path, {})[finding.rule_id] = None

    rows = []
    for photo in report.photos:
        rows.append([
            photo.relative_path,
            photo.filename,
            str(photo.size_bytes),
            photo.format or "",
            _int_or_empty(photo.width_raw),
            _int_or_empty(photo.height_raw),
            _int_or_empty(photo.width_effective),
            _int_or_empty(photo.height_effective),
            photo.orientation.value if photo.orientation else "",
            photo.read_result.value,
            photo.read_error or "",
            photo.integrity_fingerprint or "",
            photo.quick_hash or "",
            photo.sha256_full or "",
            photo.camera_make or "",
            photo.camera_model or "",
            photo.lens_model or "",
            _float_or_empty(photo.focal_length_mm),
            _float_or_empty(photo.focal_length_35mm),
            _float_or_empty(photo.aperture_f),
            _int_or_empty(photo.iso),
            _float_or_empty(photo.exposure_time_s),
            photo.datetime_original.isoformat() if photo.datetime_original else "",
            "true" if photo.has_gps else "false",
            photo.white_balance or "",
            "" if photo.flash_fired is None else ("true" if photo.flash_fired else "false"),
            statuses.get(photo.relative_path, PhotoStatus.TO_REVIEW.value),
            ";".join(findings_by_photo.get(photo.relative_path, ())),
        ])
    return _csv_bytes(INVENTORY_COLUMNS, rows, with_bom=True)


def _int_or_empty(value) -> str:
    """Texte de l'entier, ou chaîne vide si ``value`` est ``None``."""
    if value is None or isinstance(value, bool):
        return ""
    return str(value)


def _float_or_empty(value) -> str:
    """Nombre en texte, avec point décimal ; vide si ``None`` ou non fini.

    Une valeur entière est écrite sans décimale (``50``), les autres
    avec ``repr`` (``0.008``).
    """
    if value is None or isinstance(value, bool):
        return ""
    number = float(value)
    if not math.isfinite(number):
        return ""
    if number == int(number):
        return str(int(number))
    return repr(number)


# ---------------------------------------------------------------------------
# Bundle d'export.
# ---------------------------------------------------------------------------


def _resolve_max_rows(config: Mapping[str, Any]) -> int:
    report_cfg = config.get("report") if isinstance(config, Mapping) else None
    raw = (report_cfg if isinstance(report_cfg, Mapping) else {}).get("html_table_max_rows", 1000)
    if isinstance(raw, bool):
        raise ValueError(f"report.html_table_max_rows invalide : {raw!r}")
    try:
        max_rows = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"report.html_table_max_rows invalide : {raw!r}") from exc
    if max_rows < 0:
        raise ValueError(f"report.html_table_max_rows doit être >= 0 (reçu : {max_rows!r}).")
    return max_rows


def _write_bundle_atomically(entries: Sequence[tuple[Path, bytes]]) -> None:
    """Écrit tous les fichiers du bundle via temporaires puis ``os.replace``.

    L'atomicité est assurée par fichier, sans transaction ni rollback
    multi-fichiers : si un remplacement échoue après un précédent, les fichiers
    déjà remplacés restent dans leur nouvelle version et le bundle peut mêler
    deux générations. Chaque remplacement est suivi d'une synchronisation du
    dossier parent (``fsync_directory``). Refuse d'écraser un lien symbolique
    et nettoie les fichiers temporaires restants en cas d'échec.
    """
    staged: list[tuple[Path, Path]] = []
    try:
        for target, payload in entries:
            ext_target = extended_path(target)
            if ext_target.is_symlink():
                raise OSError(f"Refus d'écrire sur un lien symbolique : {target}")
            ext_parent = extended_path(target.parent)
            fd, raw_tmp = tempfile.mkstemp(
                dir=os.fspath(ext_parent),
                prefix=f".{target.name}.",
                suffix=".tmp",
            )
            tmp_path = Path(raw_tmp)
            staged.append((tmp_path, ext_target))
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        for tmp_path, ext_target in staged:
            os.replace(tmp_path, ext_target)
            fsync_directory(ext_target.parent)
    except BaseException:
        for tmp_path, _ in staged:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def export_bundle(
    report: DatasetReport,
    statuses: Mapping[str, str],
    output_dir: Path,
    config: Mapping[str, Any],
    include_inventory: bool = True,
    *,
    include_json: bool = True,
    preparation_applied: bool = False,
) -> ExportResult:
    """Exporte le bundle demandé dans ``output_dir``.

    Crée le dossier si besoin et journalise un avertissement si l'espace
    libre est faible, sans bloquer. Écrit toujours
    ``report_<dataset>_<AAAA-MM-JJ_HHhMMmSSs>.html``, puis
    ``report_<dataset>_<AAAA-MM-JJ_HHhMMmSSs>.json`` si ``include_json``,
    puis ``inventaire_<dataset>_<AAAA-MM-JJ_HHhMMmSSs>.csv`` si
    ``include_inventory`` ; ``<dataset>`` est
    ``report.default_dataset_name`` assaini. L'horodatage est calculé une
    seule fois pour les fichiers produits. Des exports à des horodatages
    différents cohabitent (aucun ancien export n'est supprimé) ; seuls des
    fichiers portant exactement le même horodatage sont écrasés
    atomiquement après génération complète des contenus. ``config`` n'est
    lue que pour ``report.html_table_max_rows`` (1000 par défaut). Aucun
    CSV de géolocalisation n'est produit : les coordonnées GPS sont exclues
    de tous les exports. ``preparation_applied`` est transmis au rapport
    HTML pour conditionner la note de fin sur l'état de la préparation. Les
    ``OSError`` de création ou d'écriture ne sont pas interceptées.
    """
    output_dir = Path(output_dir)
    ensure_directory(output_dir)
    check_free_space(output_dir)

    max_rows = _resolve_max_rows(config)
    dataset_name = _sanitize_name(report.default_dataset_name)
    stamp = _file_timestamp()

    html_file = output_dir / f"report_{dataset_name}_{stamp}.html"
    json_file = (
        output_dir / f"report_{dataset_name}_{stamp}.json"
        if include_json
        else None
    )
    inventory_file = (
        output_dir / f"inventaire_{dataset_name}_{stamp}.csv"
        if include_inventory
        else None
    )

    html_bytes = build_html_report(
        report,
        statuses,
        max_rows,
        preparation_applied=preparation_applied,
    ).encode("utf-8")

    entries: list[tuple[Path, bytes]] = [(html_file, html_bytes)]
    if json_file is not None:
        json_payload = report_to_json(
            report,
            statuses=statuses,
            include_gps=False,
            include_inventory_csv=include_inventory,
        )
        json_bytes = json.dumps(
            json_payload, ensure_ascii=False, indent=2, allow_nan=False
        ).encode("utf-8")
        entries.append((json_file, json_bytes))
    if inventory_file is not None:
        entries.append((inventory_file, build_inventory_csv(report, statuses)))

    _write_bundle_atomically(entries)

    total_rows = len(report.photos)
    return ExportResult(
        html_file=html_file,
        json_file=json_file,
        inventory_file=inventory_file,
        truncated_rows=min(total_rows, max_rows),
        total_rows=total_rows,
    )