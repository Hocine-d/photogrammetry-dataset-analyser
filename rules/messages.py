"""Gabarits de messages et de recommandations, indexés par ``rule_id``.

Les gabarits sont rédigés en français et formatés avec ``str.format`` ;
``{NBSP}`` y est toujours disponible (voir ``message_for`` et
``recommendation_for``).

Les messages décrivent des **constats** (« variation de focale »,
« risque potentiel de bruit ») et jamais des conclusions (« image
floue », « alignement impossible »). L'indexation par ``rule_id``
permettra de traduire les messages sans modifier la structure des
rapports.

Ce module héberge aussi les formateurs français (``fr_*``) partagés avec
le générateur de rapports, ainsi que deux utilitaires numériques :
``median`` et ``round_to``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any

from core.models import Finding, ReadResult

#: Espace insécable (U+00A0), insérée avant les unités et entre les
#: éléments d'une durée ou d'une heure. Disponible dans les gabarits
#: sous le nom ``{NBSP}``.
NBSP = "\u00a0"

_MOIS_FR = (
    "janvier", "février", "mars", "avril", "mai", "juin",
    "juillet", "août", "septembre", "octobre", "novembre", "décembre",
)

#: Dénominateur maximal (inclus) pour l'affichage en fraction « 1/d ».
_FRACTION_MAX_DENOMINATOR = 8000
#: Seuil strict sur |t·d − 1| pour accepter une fraction « 1/d ».
_FRACTION_TOLERANCE = 0.01


@dataclass(frozen=True, slots=True)
class RuleMessages:
    """Gabarit de message et de recommandation (``str.format``) pour une règle.

    ``recommendation`` vaut ``""`` lorsque la règle n'a pas de recommandation.
    """

    message: str
    recommendation: str = ""


#: Gabarits indexés par ``rule_id`` (ou par un identifiant de variante,
#: comme ``time_regularity_none``).
MESSAGES: Mapping[str, RuleMessages] = {
    "unreadable_file": RuleMessages(
        message="Fichier illisible : {filename}.",
        recommendation="Aucune donnée minimale n'a pu être extraite.",
    ),
    "metadata_only_files": RuleMessages(
        message="{count} fichier(s) lisible(s) uniquement au niveau des métadonnées.",
        recommendation="Ces fichiers (souvent des RAW) ne sont pas décodables en pixels "
        "par l'application.",
    ),
    "metadata_only_files_photo": RuleMessages(
        message="Fichier lisible uniquement au niveau des métadonnées.",
        recommendation="Ce fichier (souvent un RAW) n'est pas décodable en pixels "
        "par l'application.",
    ),
    "metadata_only_files_unsupported": RuleMessages(
        message="Format non pris en charge par l'application.",
        recommendation="Ce fichier (souvent un RAW) n'est pas décodable en pixels "
        "par l'application.",
    ),
    "exif_analysis_incomplete": RuleMessages(
        message="Analyse EXIF incomplète : {cause}.",
        recommendation="Vérifiez l'installation d'ExifTool puis relancez l'analyse.",
    ),
    "exif_analysis_incomplete_photo": RuleMessages(
        message="Métadonnées EXIF non analysées : {cause}.",
    ),
    "exif_warning": RuleMessages(
        message="Avertissement EXIF signalé par ExifTool : {warnings}.",
        recommendation="Les métadonnées de ce fichier sont endommagées ou inhabituelles.",
    ),
    "exif_coverage": RuleMessages(
        message="Champs EXIF clés : {summary}.",
        recommendation="Des métadonnées absentes limitent le diagnostic "
        "aux champs disponibles.",
    ),
    "exif_coverage_photo": RuleMessages(
        message="Champs EXIF clés manquants : {fields}.",
    ),
    "format_mix": RuleMessages(
        message="{count} formats réels différents détectés.",
        recommendation="Un mélange de formats peut allonger le temps de traitement "
        "photogrammétrique.",
    ),
    "camera_summary": RuleMessages(
        message="{count} appareil(s) photo identifié(s).",
    ),
    "multi_camera": RuleMessages(
        message="{count} groupes d'appareils différents détectés.",
        recommendation="L'utilisation de plusieurs boîtiers est à examiner : "
        "calibrations distinctes possibles.",
    ),
    "multi_lens": RuleMessages(
        message="{count} groupes d'objectifs différents détectés.",
        recommendation="L'utilisation de plusieurs objectifs est à examiner : "
        "calibrations distinctes possibles.",
    ),
    "focal_variation": RuleMessages(
        message="{count} focales différentes détectées.",
        recommendation="Une variation de focale peut allonger le temps de calcul du calage ; "
        "vérifiez qu'elle est intentionnelle.",
    ),
    "mixed_equipment": RuleMessages(
        message="Plusieurs appareils et plusieurs focales sont présents simultanément.",
        recommendation="Cette combinaison multiplie les groupes de calibration internes ; "
        "examinez les signalements multi_camera et focal_variation.",
    ),
    "mixed_orientation": RuleMessages(
        message="Orientations paysage et portrait effectives mêlées dans le dataset.",
        recommendation="Une orientation mixte peut compliquer ou allonger l'alignement ; "
        "vérifiez que le mélange est voulu.",
    ),
    "dimension_variation": RuleMessages(
        message="{count} couples de dimensions effectives différents détectés.",
        recommendation="Des résolutions différentes peuvent influencer le traitement ; "
        "vérifiez la cohérence du matériel et des réglages.",
    ),
    "aperture_high": RuleMessages(
        message="Ouverture de f/{aperture} (seuil indicatif f/{threshold}).",
        recommendation="Ouverture très fermée entraîne un risque possible de diffraction.",
    ),
    "iso_high": RuleMessages(
        message="Sensibilité de {iso}{NBSP}ISO (seuil indicatif {threshold}{NBSP}ISO).",
        recommendation="ISO élevé entraîne un risque potentiel de bruit",
    ),
    "slow_shutter": RuleMessages(
        message="Vitesse d'obturation de {exposure}, lente par rapport à la médiane du dataset ({median}).",
        recommendation="Une vitesse lente accroît le risque de flou de bougé.",
    ),
    "flash_fired": RuleMessages(
        message="Flash déclenché lors de la prise de vue.",
        recommendation=(
            "L'usage du flash peut entraîner des variations d'éclairage, "
            "d'ombres ou de reflets entre les vues (à vérifier sauf utilisation volontaire)."
        ),
    ),
    "exposure_distribution": RuleMessages(
        message="Distribution des paramètres d'exposition établie sur {count} photographies.",
    ),
    "white_balance_variation": RuleMessages(
        message="{count} valeurs de balance des blancs différentes.",
        recommendation="Variation des informations de balance des blancs : elle ne décrit pas "
        "nécessairement un écart colorimétrique visible.",
    ),
    "gps_coverage": RuleMessages(
        message="Couverture GPS : {usable} photographie(s) géolocalisée(s) de façon exploitable "
        "sur {total} ({rate}{NBSP}%).",
    ),
    "gps_incomplete": RuleMessages(
        message="Données GPS présentes mais incomplètes ou non interprétables.",
        recommendation="Latitude ou longitude absente, non numérique ou hors bornes, "
        "ou position (0, 0).",
    ),
    "capture_span": RuleMessages(
        message="{count} photographies ({base}) ont été acquises entre le {start} et le {end}, "
        "pour une durée totale de {duration}.",
    ),
    "close_captures": RuleMessages(
        message="{pairs} paire(s) de prises de vue rapprochées (écart inférieur ou égal à "
        "{threshold}{NBSP}s) dans la cohorte « {base} ».",
        recommendation="Un intervalle court n'est pas une preuve de doublon : "
        "il peut s'agir de vues successives utiles.",
    ),
    "close_captures_photo": RuleMessages(
        message="Prise de vue rapprochée d'une autre photographie "
        "(écart inférieur ou égal à {threshold}{NBSP}s).",
    ),
    "burst_series": RuleMessages(
        message="{count} série(s) de prises de vue en rafale détectée(s) "
        "({min_length} photographies consécutives ou plus, écart inférieur ou égal à "
        "{threshold}{NBSP}s).",
    ),
    "burst_series_photo": RuleMessages(
        message="Fait partie d'une série en rafale de {length} photographies "
        "(écart inférieur ou égal à {threshold}{NBSP}s).",
    ),
    "time_regularity": RuleMessages(
        message="Régime d'acquisition dominant : écart médian de {median}{NBSP}s entre "
        "photographies, couvrant {coverage}{NBSP}% des {count} photographies datées ({base}).",
    ),
    "time_regularity_none": RuleMessages(
        message="Aucun régime régulier calculable pour la cohorte « {base} » : "
        "les dates ne présentent pas d'écart strictement positif.",
    ),
    "duplicate_exact": RuleMessages(
        message="Doublon binaire exact : {count} fichiers strictement identiques.",
        recommendation="Vérifiez si ces fichiers sont des copies volontaires.",
    ),
    "duplicate_exact_photo": RuleMessages(
        message="Doublon binaire exact avec {others} autre(s) photographie(s).",
        recommendation="Vérifiez si ce fichier est une copie volontaire.",
    ),
    "ignored_files": RuleMessages(
        message="{count} fichier(s) non image ou d'extension non prise en charge ignoré(s).",
    ),
}


def message_for(rule_id: str, **values) -> str:
    """Formate le message d'une règle avec les valeurs fournies.

    ``NBSP`` est ajouté automatiquement : le passer dans ``values`` lève
    ``TypeError``. Lève ``KeyError`` si ``rule_id`` est inconnu ou si une
    valeur requise par le gabarit manque.
    """
    template = MESSAGES[rule_id].message
    return template.format(NBSP=NBSP, **values)


def recommendation_for(rule_id: str, **values) -> str:
    """Formate la recommandation d'une règle (``""`` si elle n'en a pas).

    Sans recommandation, renvoie ``""`` sans formater : les valeurs
    passées sont ignorées. Sinon, mêmes erreurs que ``message_for``.
    ``KeyError`` si ``rule_id`` est inconnu, dans tous les cas.
    """
    template = MESSAGES[rule_id].recommendation
    if not template:
        return ""
    return template.format(NBSP=NBSP, **values)


#: Libellés français des champs clés suivis par ``exif_coverage`` pour la
#: fiche individuelle d'une photographie.
EXIF_KEY_FIELD_LABELS: Mapping[str, str] = MappingProxyType(
    {
        "camera": "Appareil",
        "focal_length_mm": "Focale",
        "datetime_original": "Date",
    }
)


def _positive_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _finite_number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if math.isfinite(number):
            return number
    return None


def _photo_variant(
    finding: Finding, relative_path: str
) -> tuple[str, dict[str, Any]] | None:
    """Clé de variante individuelle et valeurs pour la photo désignée."""
    details = finding.details
    match finding.rule_id:
        case "exif_coverage":
            missing_by_file = details.get("missing_key_fields")
            if isinstance(missing_by_file, Mapping):
                missing = missing_by_file.get(relative_path)
                if isinstance(missing, tuple) and missing:
                    labels = [
                        EXIF_KEY_FIELD_LABELS[field]
                        for field in missing
                        if isinstance(field, str) and field in EXIF_KEY_FIELD_LABELS
                    ]
                    if labels:
                        return "exif_coverage_photo", {"fields": ", ".join(labels)}
        case "metadata_only_files":
            file_results = details.get("file_results")
            if isinstance(file_results, Mapping):
                result = file_results.get(relative_path)
                if result == ReadResult.METADATA_ONLY.value:
                    return "metadata_only_files_photo", {}
                if result == ReadResult.UNSUPPORTED.value:
                    return "metadata_only_files_unsupported", {}
        case "exif_analysis_incomplete":
            cause = details.get("cause")
            if isinstance(cause, str) and cause.strip():
                return "exif_analysis_incomplete_photo", {"cause": cause}
        case "duplicate_exact":
            files = details.get("files")
            if (
                isinstance(files, tuple)
                and relative_path in files
                and len(files) >= 2
            ):
                return "duplicate_exact_photo", {"others": len(files) - 1}
        case "burst_series":
            series = details.get("series")
            threshold = _finite_number(details.get("threshold_s"))
            if isinstance(series, tuple) and threshold is not None:
                for entry in series:
                    if not isinstance(entry, Mapping):
                        continue
                    files = entry.get("files")
                    length = _positive_int(entry.get("length"))
                    if (
                        isinstance(files, tuple)
                        and relative_path in files
                        and length is not None
                    ):
                        return "burst_series_photo", {
                            "length": length,
                            "threshold": fr_number(threshold, 2),
                        }
        case "close_captures":
            threshold = _finite_number(details.get("threshold_s"))
            if threshold is not None:
                return "close_captures_photo", {
                    "threshold": fr_number(threshold, 2),
                }
    return None


def photo_texts_for(finding: Finding, relative_path: str) -> tuple[str, str]:
    """Message et recommandation adaptés à la fiche d'une photographie.

    Les constats de lot (``SUBSET``) sont reformulés individuellement à
    partir de leurs ``details`` structurés : ``exif_coverage`` (champs clés
    manquants), ``metadata_only_files`` (résultat de lecture du fichier),
    ``exif_analysis_incomplete`` (cause), ``duplicate_exact`` (nombre
    d'autres fichiers identiques), ``burst_series`` (longueur de la série)
    et ``close_captures`` (seuil). Repli sur ``finding.message`` et
    ``finding.recommendation`` si la photo n'est pas concernée ou si
    l'information structurée manque.
    """
    if relative_path not in finding.affected_files:
        return finding.message, finding.recommendation
    variant = _photo_variant(finding, relative_path)
    if variant is None:
        return finding.message, finding.recommendation
    key, values = variant
    return (
        message_for(key, **values),
        recommendation_for(key, **values) or finding.recommendation,
    )


# ---------------------------------------------------------------------------
# Formateurs français — virgule décimale, espaces insécables.
# ---------------------------------------------------------------------------


def fr_number(value: float, decimals: int = 1) -> str:
    """Formate un nombre en français : virgule décimale, sans milliers.

    Renvoie un entier sans décimale si ``value`` est entière ; sinon
    arrondit à ``decimals`` décimales en retirant les zéros finals.

    Défauts connus (non corrigés) :

    - avec ``decimals == 0`` sur un non-entier, ``rstrip("0")`` tronque
      aussi les zéros de la partie entière (``10.4`` donne ``"1"``,
      ``0.4`` donne ``""``) ;
    - une petite valeur négative donne ``"-0"`` (``-0.01`` avec
      ``decimals=1``).
    """
    if value == int(value):
        return str(int(value))
    text = f"{value:.{decimals}f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")


def fr_mm(value: float) -> str:
    """Focale en millimètres : « 35 mm » ou « 24,5 mm » (une décimale au plus)."""
    return f"{fr_number(value, 1)}{NBSP}mm"


def fr_seconds(value: float, decimals: int = 1) -> str:
    """Secondes : « 0,5 s » (``decimals`` décimales au plus).

    Hérite du défaut de ``fr_number`` lorsque ``decimals == 0``.
    """
    return f"{fr_number(value, decimals)}{NBSP}s"


def _fr_human_duration(total_days: int) -> str:
    """Durée approximative « humaine » au-delà de 60 jours.

    Conversions conventionnelles : 1 mois = 30 jours, 1 an = 365 jours.
    Les jours sont tronqués (heures ignorées à cette échelle). Les
    composantes nulles sont omises ; le préfixe ``≈`` signale l'arrondi.
    """
    if total_days < 365:
        months, days = divmod(total_days, 30)
        if months and days:
            day_word = "jour" if days == 1 else "jours"
            return f"≈{NBSP}{months}{NBSP}mois et {days}{NBSP}{day_word}"
        if months:
            return f"≈{NBSP}{months}{NBSP}mois"
        day_word = "jour" if days == 1 else "jours"
        return f"≈{NBSP}{days}{NBSP}{day_word}"
    years, remainder = divmod(total_days, 365)
    months, days = divmod(remainder, 30)
    if months >= 12:
        years += 1
        months = 0
        days = 0
    year_word = "an" if years == 1 else "ans"
    if months and days:
        day_word = "jour" if days == 1 else "jours"
        return (
            f"≈{NBSP}{years}{NBSP}{year_word}, {months}{NBSP}mois "
            f"et {days}{NBSP}{day_word}"
        )
    if months:
        return f"≈{NBSP}{years}{NBSP}{year_word}, {months}{NBSP}mois"
    if days:
        day_word = "jour" if days == 1 else "jours"
        return f"≈{NBSP}{years}{NBSP}{year_word} et {days}{NBSP}{day_word}"
    return f"≈{NBSP}{years}{NBSP}{year_word}"


def fr_duration(seconds: float) -> str:
    """Formate une durée : « 45 s », « 12 min 30 s », « 1 h 08 min 12 s ».

    Une valeur négative est ramenée à 0. Sous 60 s, une décimale est
    conservée (« 12,5 s ») seulement si la valeur s'écarte de plus de
    0,05 s de l'entier le plus proche ; sinon elle est arrondie, d'où
    « 60 s » pour 59,97 s. À partir de 60 s, l'arrondi est à la seconde ;
    les secondes sont sur deux chiffres, et les minutes aussi dès que
    l'heure est affichée.

    Au-delà, le format s'adapte : de 48 h à 60 jours inclus, jours, heures
    et minutes (« 2 j 03 h 07 min », secondes abandonnées) ; au-delà de
    60 jours, durée humaine approximative (« ≈ 2 mois et 15 jours »,
    « ≈ 12 ans, 2 mois et 19 jours »).
    """
    if seconds < 0:
        seconds = 0.0
    if seconds < 60:
        if abs(seconds - round(seconds)) > 0.05:
            return f"{fr_number(seconds, 1)}{NBSP}s"
        return f"{int(round(seconds))}{NBSP}s"
    total = int(round(seconds))
    if total < 48 * 3600:
        hours, remainder = divmod(total, 3600)
        minutes, secs = divmod(remainder, 60)
        if hours > 0:
            return f"{hours}{NBSP}h{NBSP}{minutes:02d}{NBSP}min{NBSP}{secs:02d}{NBSP}s"
        return f"{minutes}{NBSP}min{NBSP}{secs:02d}{NBSP}s"
    if total <= 60 * 86400:
        days, remainder = divmod(total, 86400)
        hours, remainder = divmod(remainder, 3600)
        minutes = remainder // 60
        return (
            f"{days}{NBSP}j{NBSP}{hours:02d}{NBSP}h{NBSP}"
            f"{minutes:02d}{NBSP}min"
        )
    return _fr_human_duration(total // 86400)


def fr_datetime(dt: datetime) -> str:
    """Formate une date : « 26 janvier 2024 à 23 h 05 min 13 s ».

    Précision à la seconde ; fractions de seconde et fuseau horaire
    ignorés.
    """
    return (
        f"{dt.day} {_MOIS_FR[dt.month - 1]} {dt.year} à "
        f"{dt.hour:02d}{NBSP}h{NBSP}{dt.minute:02d}{NBSP}min{NBSP}{dt.second:02d}{NBSP}s"
    )


def fr_shutter(seconds: float) -> str:
    """Vitesse d'obturation : « 1/250 s » ou « 0,5 s ».

    Renvoie « — » si ``seconds`` n'est pas strictement positif. Avec
    t = ``seconds``, la fraction « 1/d » est utilisée si d (l'entier le
    plus proche de 1/t) vérifie 3 ≤ d ≤ 8000 et |t·d − 1| < 0,01. Sinon,
    t est affiché en secondes avec au plus deux décimales : notamment dès
    0,4 s (d ≤ 2, les dénominateurs 1 et 2 sont exclus) et pour d > 8000,
    où la valeur arrondie s'affiche « 0 s ».
    """
    if seconds <= 0:
        return "—"
    denominator = round(1.0 / seconds)
    if 3 <= denominator <= _FRACTION_MAX_DENOMINATOR:
        if abs(seconds * denominator - 1.0) < _FRACTION_TOLERANCE:
            return f"1/{denominator}{NBSP}s"
    return f"{fr_number(seconds, 2)}{NBSP}s"


def fr_aperture(value: float) -> str:
    """Ouverture : « f/8 » ou « f/1,4 » (une décimale au plus, sans espace)."""
    return f"f/{fr_number(value, 1)}"


def fr_percent(ratio: float) -> str:
    """Formate un ratio en pourcentage : ``0.256`` donne « 25,6 % ».

    ``ratio`` est une proportion (1.0 pour 100 %), pas un pourcentage ;
    une décimale au plus.
    """
    return f"{fr_number(ratio * 100.0, 1)}{NBSP}%"


def fr_volume(size_bytes: int) -> str:
    """Formate une taille en base binaire (1 Ko = 1024 octets).

    Les valeurs négatives sont ramenées à 0. Les octets restent entiers
    (« 0 octet », « 1 octet », « 2 octets ») ; Ko et Mo gardent une
    décimale fixe, Go et To deux, avec la virgule française. Le passage
    d'unité est testé sur la valeur arrondie pour ne jamais afficher
    ``1024,0 Ko``, ``1024,0 Mo`` ou ``1024,00 Go`` ; au-delà de
    1024 To, l'affichage reste en To.
    """
    size = max(0, int(size_bytes))
    if size < 1024:
        unit = "octet" if size <= 1 else "octets"
        return f"{size}{NBSP}{unit}"

    for unit, decimals, divisor in (
        ("Ko", 1, 1024),
        ("Mo", 1, 1024 ** 2),
        ("Go", 2, 1024 ** 3),
        ("To", 2, 1024 ** 4),
    ):
        value = size / divisor
        text = f"{value:.{decimals}f}"
        if unit == "To" or float(text) < 1024:
            return f"{text.replace('.', ',')}{NBSP}{unit}"
    # Inatteignable : la dernière unité (« To ») retourne toujours.
    return f"{size}{NBSP}octets"


# ---------------------------------------------------------------------------
# Utilitaires numériques.
# ---------------------------------------------------------------------------


def median(values) -> float | None:
    """Médiane d'un itérable numérique, en ``float`` ; ``None`` s'il est vide."""
    ordered = sorted(values)
    if not ordered:
        return None
    middle = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return float(ordered[middle])
    return (float(ordered[middle - 1]) + float(ordered[middle])) / 2.0


def round_to(value: float, step: float) -> float:
    """Arrondit ``value`` au multiple de ``step`` le plus proche.

    Utilise ``round`` (arrondi au pair en cas d'égalité). Renvoie
    ``value`` inchangée si ``step`` n'est pas strictement positif.
    """
    if step <= 0:
        return value
    return round(value / step) * step


__all__ = [
    "EXIF_KEY_FIELD_LABELS",
    "MESSAGES",
    "NBSP",
    "RuleMessages",
    "fr_aperture",
    "fr_datetime",
    "fr_duration",
    "fr_mm",
    "fr_number",
    "fr_percent",
    "fr_seconds",
    "fr_shutter",
    "fr_volume",
    "math",
    "median",
    "message_for",
    "photo_texts_for",
    "recommendation_for",
    "round_to",
]
