"""Texte du panneau de détail d'une photographie (HTML pour un QLabel),
sans Qt.

Inspecteur compact pensé pour une largeur réduite (~260–300 px) :

- identité du fichier et statut de décision (``Conservée`` / ``Rejetée`` /
  ``Non exploitable``), état de lecture affiché uniquement hors nominal ;
- fiche technique concise (format, dimensions, orientation, volume),
  exposition compacte alignée sur les règles (focale, ouverture, vitesse, ISO,
  état du flash), date et état GPS, matériel (boîtier · objectif) ;
- **Signalements** propres à la photographie (``PHOTO`` et ``SUBSET`` ; les
  constats ``PROFILE`` restent dans la vue « Profil dataset »), avec des messages et
  recommandations individualisés pour les constats de lot (``exif_coverage``,
  ``metadata_only_files``, ``exif_analysis_incomplete``, ``duplicate_exact``,
  ``burst_series``, ``close_captures``) ;
- **Particularités vs lot** : uniquement les critères de groupe minoritaires
  (part strictement inférieure à ``MINORITY_SHARE_THRESHOLD``, 15 % par défaut),
  la répartition complète vivant dans la vue « Profil dataset ».

Tout texte provenant des fichiers ou des règles (noms, messages, erreurs) est
échappé : un ``&`` ou un ``<`` dans un nom de fichier ne casse pas l'affichage.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from html import escape
from types import MappingProxyType
from typing import Any

from core.models import (
    ORIENTATION_LABELS,
    SEVERITY_LABELS,
    SEVERITY_ORDER,
    Finding,
    GpsState,
    PhotoRecord,
    PhotoStatus,
    ReadResult,
)
from rules.catalog import RuleCategory, rule_category
from rules.messages import (
    NBSP,
    fr_aperture,
    fr_mm,
    fr_percent,
    fr_shutter,
    fr_volume,
    photo_texts_for,
)
from rules.profile import (
    DEFAULT_FOCAL_ROUNDING_MM,
    GROUP_KINDS,
    KIND_FILTER_LABELS,
    ProfileGroup,
    photo_groups,
)

#: Couleurs des niveaux (partagées avec la vue « Profil dataset »).
SEVERITY_COLORS: Mapping[str, str] = MappingProxyType(
    {
        "information": "#38bdf8",
        "attention": "#e6ea08",
        "avertissement": "#f59e0b",
        "problematique": "#ef4444",
    }
)
MUTED_COLOR = "#9aa3b2"

#: Seuil (strict) en dessous duquel un groupe est signalé comme particularité.
MINORITY_SHARE_THRESHOLD = 0.15

#: Libellés de groupes propres au panneau de détail, prioritaires sur
#: ``KIND_FILTER_LABELS`` (le reste de l'interface garde ses libellés).
_DETAIL_KIND_LABELS: Mapping[str, str] = MappingProxyType(
    {
        "white_balance": "Balance WB",
    }
)

#: Libellés français, couleurs et symboles de présentation des statuts (alignés
#: sur ``STATUS_GROUP_OF_CODE`` / ``STATUS_GROUP_LABELS`` de ``gui/results_view.py``).
_STATUS_DISPLAY: Mapping[str, tuple[str, str, str | None]] = MappingProxyType(
    {
        PhotoStatus.TO_REVIEW.value: ("Conservée", "#22c55e", "\u2714\ufe0f"),
        PhotoStatus.KEPT.value: ("Conservée", "#22c55e", "\u2714\ufe0f"),
        PhotoStatus.REJECTED.value: ("Rejetée", "#ef4444", "\u274c"),
        PhotoStatus.UNUSABLE.value: ("Non exploitable", "#6b7280", None),
    }
)

#: Libellés français courts pour les résultats de lecture non nominaux.
_READ_RESULT_LABELS: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        ReadResult.OK.value: ("Lecture OK", MUTED_COLOR),
        ReadResult.METADATA_ONLY.value: ("Métadonnées seules", "#f59e0b"),
        ReadResult.UNREADABLE.value: ("Illisible", "#ef4444"),
        ReadResult.UNSUPPORTED.value: ("Format non supporté", MUTED_COLOR),
    }
)

#: Association règle -> champ d'exposition à mettre en évidence.
_EXPOSURE_RULE_FIELDS: Mapping[str, str] = MappingProxyType(
    {
        "aperture_high": "aperture",
        "slow_shutter": "shutter",
        "iso_high": "iso",
        "flash_fired": "flash",
    }
)

_KIND_ORDER: Mapping[str, int] = MappingProxyType(
    {kind: idx for idx, (kind, _title) in enumerate(GROUP_KINDS)}
)

EMPTY_MESSAGE = "Sélectionnez une photographie pour le détail de ses signalements."

_SEVERITY_RANK: Mapping[str, int] = MappingProxyType(
    {code: idx for idx, code in enumerate(SEVERITY_ORDER)}
)


def _is_finite(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _is_positive_finite(value: Any) -> bool:
    return _is_finite(value) and value > 0


def _is_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _escape_html_lines(text: str | None) -> str:
    if not text:
        return ""
    return escape(str(text)).replace("\r\n", "<br>").replace("\n", "<br>")


def _colored(
    text: str,
    color: str,
    *,
    bold: bool = False,
    italic: bool = False,
    escaped: bool = False,
) -> str:
    content = text if escaped else escape(str(text))
    style = f"color:{escape(color, quote=True)};"
    if italic:
        style += "font-style:italic;"
    span = f'<span style="{style}">{content}</span>'
    return f"<b>{span}</b>" if bold else span


def _muted(text: str, *, italic: bool = False, escaped: bool = False) -> str:
    return _colored(text, MUTED_COLOR, italic=italic, escaped=escaped)


def _status_badge(status_code: str | PhotoStatus | None) -> str:
    if status_code is None:
        return ""
    code = status_code.value if isinstance(status_code, PhotoStatus) else str(status_code)
    entry = _STATUS_DISPLAY.get(code)
    if entry is None:
        return ""
    label, color, symbol = entry
    if symbol is None:
        return " \u2014 " + _colored(label, color, bold=True)
    return f" {_colored(symbol, color)} {_colored(label, color, bold=True)}"


def _technical_lines(photo: PhotoRecord) -> list[str]:
    lines: list[str] = []
    parts: list[str] = []
    if photo.format:
        parts.append(escape(photo.format))
    if _is_non_negative_int(photo.width_effective) and _is_non_negative_int(photo.height_effective):
        parts.append(f"{photo.width_effective}\u00d7{photo.height_effective}")
    if photo.orientation is not None:
        ori = ORIENTATION_LABELS.get(photo.orientation.value, photo.orientation.value)
        parts.append(escape(ori))
    if _is_non_negative_int(photo.size_bytes):
        parts.append(escape(fr_volume(photo.size_bytes)))
    if parts:
        lines.append(_muted(" \u00b7 ".join(parts), escaped=True))

    read_code = photo.read_result.value
    if read_code != ReadResult.OK.value or photo.read_error:
        read_label, read_color = _READ_RESULT_LABELS.get(read_code, (read_code, MUTED_COLOR))
        text = _colored(read_label, read_color, bold=read_code == ReadResult.UNREADABLE.value)
        if photo.read_error:
            text += " " + _muted(f"({_escape_html_lines(photo.read_error)})", escaped=True)
        lines.append(text)
    return lines


def _exposure_highlights(own_findings: Iterable[Finding]) -> dict[str, str]:
    best: dict[str, tuple[int, str]] = {}
    for finding in own_findings:
        field = _EXPOSURE_RULE_FIELDS.get(finding.rule_id)
        if field is None:
            continue
        code = finding.severity.value
        rank = _SEVERITY_RANK.get(code, len(SEVERITY_ORDER))
        color = SEVERITY_COLORS.get(code, MUTED_COLOR)
        current = best.get(field)
        if current is None or rank < current[0]:
            best[field] = (rank, color)
    return {field: color for field, (_rank, color) in best.items()}


def _exposure_line(photo: PhotoRecord, own_findings: Iterable[Finding]) -> str:
    """Ligne compacte focale · ouverture · vitesse · ISO · état du flash (alignée sur les règles)."""
    highlights = _exposure_highlights(own_findings)
    tokens: list[str] = []
    if _is_positive_finite(photo.focal_length_mm):
        tokens.append(escape(fr_mm(float(photo.focal_length_mm))))
    if _is_positive_finite(photo.aperture_f):
        text = fr_aperture(float(photo.aperture_f))
        color = highlights.get("aperture")
        tokens.append(_colored(text, color, bold=True) if color else escape(text))
    if _is_positive_finite(photo.exposure_time_s):
        text = fr_shutter(float(photo.exposure_time_s))
        color = highlights.get("shutter")
        tokens.append(_colored(text, color, bold=True) if color else escape(text))
    if _is_non_negative_int(photo.iso):
        text = f"ISO{NBSP}{photo.iso}"
        color = highlights.get("iso")
        tokens.append(_colored(text, color, bold=True) if color else escape(text))
    if photo.flash_fired is True:
        text = "Flash déclenché"
        color = highlights.get("flash")
        tokens.append(_colored(text, color, bold=True) if color else escape(text))
    elif photo.flash_fired is False:
        tokens.append(_muted("Flash non déclenché"))
    return " \u00b7 ".join(tokens)


def _date_gps_line(photo: PhotoRecord) -> str:
    if (
        photo.read_result == ReadResult.UNREADABLE
        and photo.datetime_original is None
        and not photo.has_gps
        and photo.gps_state == GpsState.ABSENT
    ):
        return ""
    parts: list[str] = []
    if photo.datetime_original is not None:
        parts.append(escape(photo.datetime_original.strftime("%d/%m/%Y %H:%M:%S")))
    else:
        parts.append(_colored("Sans date", "#e6ea08"))

    if photo.has_gps:
        gps_text = "GPS"
        if photo.gps is not None and _is_finite(photo.gps.altitude_m):
            # Arrondi entier direct : évite fr_number(x, 0) qui tronque les zéros entiers.
            alt_int = int(round(float(photo.gps.altitude_m)))
            gps_text += f" (alt.{NBSP}{alt_int}{NBSP}m)"
        parts.append(escape(gps_text))
    elif photo.gps_state == GpsState.INCOMPLETE:
        parts.append(_colored("GPS incomplet", "#f59e0b"))
    else:
        parts.append(_muted("Sans GPS"))
    return " \u00b7 ".join(parts)


def _gear_line(photo: PhotoRecord) -> str:
    parts = []
    if photo.camera_label:
        parts.append(escape(photo.camera_label))
    if photo.lens_model and photo.lens_model.strip():
        parts.append(escape(" ".join(photo.lens_model.split())))
    return " \u00b7 ".join(parts)


def _own_findings(findings: Iterable[Finding] | None) -> list[Finding]:
    own = [
        f for f in (findings or ())
        if rule_category(f.rule_id) is not RuleCategory.PROFILE
    ]
    own.sort(key=lambda f: _SEVERITY_RANK.get(f.severity.value, len(SEVERITY_ORDER)))
    return own


def _finding_lines(own: Iterable[Finding], relative_path: str) -> list[str]:
    """Signalements de la photo (hors profil), les plus graves d'abord."""
    lines: list[str] = []
    for finding in own:
        code = finding.severity.value
        level = SEVERITY_LABELS.get(code, code)
        color = SEVERITY_COLORS.get(code, MUTED_COLOR)
        message, recommendation = photo_texts_for(finding, relative_path)
        lines.append(
            f'\u2022 {_colored(level, color, bold=True)}'
            f" \u2794 {_escape_html_lines(message)}"
        )
        if recommendation:
            lines.append(
                "&nbsp;&nbsp;&nbsp;"
                + _muted(
                    _escape_html_lines(recommendation),
                    italic=True,
                    escaped=True,
                )
            )
    return lines


def _minority_lines(
    photo: PhotoRecord,
    groups: Mapping[str, Mapping[Any, ProfileGroup]] | None,
    focal_rounding_mm: float,
    threshold: float,
) -> list[str]:
    """Critères où la photo appartient à un groupe minoritaire (< ``threshold``)."""
    if (
        photo.read_result == ReadResult.UNREADABLE
        or not isinstance(groups, Mapping)
        or threshold <= 0
    ):
        return []
    rounding = (
        float(focal_rounding_mm)
        if _is_positive_finite(focal_rounding_mm)
        else DEFAULT_FOCAL_ROUNDING_MM
    )
    outliers: list[tuple[float, int, str, Any, str, ProfileGroup]] = []
    for kind, key, label in photo_groups(photo, rounding):
        kind_groups = groups.get(kind)
        if not isinstance(kind_groups, Mapping):
            continue
        group = kind_groups.get(key)
        if group is None or not _is_finite(group.share):
            continue
        if 0.0 <= group.share < threshold:
            outliers.append(
                (
                    float(group.share),
                    _KIND_ORDER.get(kind, len(GROUP_KINDS)),
                    kind,
                    key,
                    label,
                    group,
                )
            )
    if not outliers:
        return []
    outliers.sort(key=lambda item: (item[0], item[1]))
    lines: list[str] = []
    for _share, _order, kind, key, label, group in outliers:
        kind_label = _DETAIL_KIND_LABELS.get(kind, KIND_FILTER_LABELS.get(kind, kind))
        plural = "s" if group.count > 1 else ""
        value_html = _muted(label, italic=True) if key is None else escape(label)
        lines.append(
            f"\u2022 {_muted(kind_label + ' :')} {value_html} "
            + _muted(f"\u2014 {group.count} photo{plural} ({fr_percent(group.share)})")
        )
    return lines


def build_detail_html(
    path: str,
    photo: PhotoRecord | None,
    findings: Iterable[Finding] | None,
    groups: Mapping[str, Mapping[Any, ProfileGroup]] | None = None,
    *,
    focal_rounding_mm: float = DEFAULT_FOCAL_ROUNDING_MM,
    selected_count: int = 1,
    status_code: str | PhotoStatus | None = None,
    minority_share_threshold: float = MINORITY_SHARE_THRESHOLD,
) -> str:
    """HTML du panneau de détail.

    ``groups`` : effectifs du dataset ; s'il est absent, la section
    « Particularités vs lot » est omise. ``focal_rounding_mm`` doit correspondre
    à celui avec lequel ``groups`` a été calculé.
    ``status_code`` : code de décision courant (``to_review`` / ``kept`` /
    ``rejected`` / ``unusable``).
    """
    threshold = (
        float(minority_share_threshold)
        if _is_finite(minority_share_threshold) and 0.0 <= minority_share_threshold <= 1.0
        else MINORITY_SHARE_THRESHOLD
    )
    lines = [f"<b>{escape(path or '')}</b>{_status_badge(status_code)}"]
    if selected_count > 1:
        lines.append(f"<i>{selected_count} photographies sélectionnées \u2014 photo active</i>")

    own = _own_findings(findings)
    if photo is not None:
        lines.extend(_technical_lines(photo))
        exposure = _exposure_line(photo, own)
        if exposure:
            lines.append(exposure)
        date_gps = _date_gps_line(photo)
        if date_gps:
            lines.append(date_gps)
        gear = _gear_line(photo)
        if gear:
            lines.append(_muted(gear, escaped=True))

    lines.append("")
    lines.append("<b>Signalements</b>")
    finding_lines = _finding_lines(own, path)
    lines.extend(finding_lines or [_muted("Aucun signalement.", italic=True)])

    if photo is not None:
        minority = _minority_lines(photo, groups, focal_rounding_mm, threshold)
        if minority:
            lines.append("")
            lines.append("<b>Particularités vs lot</b>")
            lines.extend(minority)

    return "<br>".join(lines)