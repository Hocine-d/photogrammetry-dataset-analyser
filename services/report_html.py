"""Rendu HTML du rapport d'analyse.

Une page autonome (CSS et JavaScript en ligne, aucune ressource
externe) qui répond aux questions dans l'ordre où on se les pose :

1. **Tableau de bord** : les 9 cartes de synthèse (grille 3 × 3,
   détails repliés par défaut), puis les paragraphes narratifs non
   temporels et le bloc « Information d'exposition », en tête du rapport ;
2. **Signalements des photographies** : les signalements de photo et de
   lot, regroupés par règle, les plus graves d'abord, avec les fichiers
   concernés, puis la phrase de répartition par niveau et les
   signalements les plus fréquents ;
3. **Profil du dataset** : les points d'attention (constats de profil
   assortis d'une recommandation : appareils mixtes, focales
   variables…) lus UNE fois, puis la répartition par appareil,
   objectif, focale, dimensions, orientation, format, balance des
   blancs, GPS, ISO, ouverture et vitesse, et la régularité
   d'acquisition. Chaque groupe est cliquable et filtre la table ;
4. **Chronologie** : l'acquisition dans le temps, photos à signaler en
   relief ; omise s'il n'y a aucune cohorte d'au moins deux photos ;
5. **Photographies** : la table, triable et filtrable, plafonnée à un
   nombre maximal de lignes (bandeau d'avertissement si elle est
   tronquée), une ligne dépliable par photo qui a des signalements.

Principes :

- Le niveau d'une photographie vient des seules anomalies de photo et
  des constats de lot (``rules.catalog.photo_findings_index``) : les
  constats de profil désignent presque toutes les photos et
  teinteraient toute la table.
- Sans JavaScript, la page reste complète et lisible : tout est dans
  le HTML, les ``<details>`` natifs déplient les signalements ; le
  JavaScript n'ajoute que les filtres, le tri et les raccourcis
  (éléments marqués ``js-only``).
- Tout texte venant des fichiers ou des règles est échappé ; le
  JavaScript n'utilise jamais ``innerHTML``.
- Aucun constat n'est une conclusion : le rapport décrit et ordonne, il
  ne décide pas. Le niveau n'est jamais une décision d'exclusion.
"""

from __future__ import annotations

import html
import json
import logging
import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypeGuard

if TYPE_CHECKING:
    from services.report_generator import EquipmentFacts

from core.models import (
    ORIENTATION_LABELS,
    SEVERITY_LABELS,
    SEVERITY_ORDER,
    STATUS_GROUP_LABELS,
    STATUS_GROUP_OF_CODE,
    DatasetReport,
    Finding,
    PhotoRecord,
    ReadResult,
    Scope,
    Severity,
    is_naive_datetime,
)
from core.time_range import format_time_range, split_time_sessions
from rules.catalog import (
    RuleCategory,
    ordered_rule_ids,
    photo_findings_index,
    rule_category,
    rule_label,
)
from rules.messages import (
    fr_aperture,
    fr_duration,
    fr_number,
    fr_percent,
    fr_shutter,
    fr_volume,
)
from rules.profile import (
    DEFAULT_FOCAL_ROUNDING_MM,
    GROUP_KINDS,
    KIND_FILTER_LABELS,
    UNSPECIFIED_LABEL,
    ProfileGroup,
    build_groups,
    group_key,
    has_summary_metadata,
)

LOGGER = logging.getLogger(__name__)

#: Code de niveau d'une photographie sans signalement.
NONE_LEVEL = "none"
#: Libellé affiché pour ``NONE_LEVEL``.
LEVEL_NONE_LABEL = "Sans signalement"
#: Rang de chaque code de ``SEVERITY_ORDER`` (0 = le plus grave) : le
#: tri « par niveau décroissant » est un tri par rang croissant.
SEVERITY_RANK = {code: index for index, code in enumerate(SEVERITY_ORDER)}

#: Lignes affichées par carte de groupes ; le reste est résumé en
#: « + N autres groupes » (le groupe « Non renseigné » reste affiché).
MAX_BAR_ROWS = 10
#: Éléments listés au plus : constats par règle dans « Signalements des
#: photographies », fichiers ignorés dans la carte « Fichiers détectés » ;
#: le reste est résumé.
MAX_FILES_LISTED = 25
#: Nombre de fichiers illisibles à partir duquel la liste complète de la
#: carte « Photographies analysées » passe dans une zone à défilement
#: local (tous les noms restent présents dans le HTML).
UNREADABLE_SCROLL_THRESHOLD = 20
#: Au-delà de ce nombre de photographies dans une cohorte, la
#: chronologie les regroupe en colonnes pour rester légère.
TIMELINE_TICK_LIMIT = 800
#: Nombre de colonnes de la chronologie regroupée.
TIMELINE_BINS = 400

#: Critères propres au rapport, absents de la vue « Profil » de
#: l'application (couples code, titre de carte).
EXTRA_KINDS: tuple[tuple[str, str], ...] = (
    ("iso", "Sensibilités (ISO)"),
    ("aperture", "Ouvertures"),
    ("shutter", "Vitesses d'obturation"),
)
_EXTRA_KIND_KEYS: frozenset[str] = frozenset(kind for kind, _title in EXTRA_KINDS)
#: Libellés des sélecteurs de filtre de la table, par critère.
FILTER_LABELS: dict[str, str] = {
    **KIND_FILTER_LABELS,
    "iso": "ISO",
    "aperture": "Ouverture",
    "shutter": "Vitesse",
}
#: Titres des cartes du profil, par critère.
KIND_TITLES: dict[str, str] = {**dict(GROUP_KINDS), **dict(EXTRA_KINDS)}
#: Tous les critères, dans l'ordre d'affichage : ceux du profil, puis
#: les critères supplémentaires.
ALL_KINDS: tuple[str, ...] = tuple(KIND_TITLES)
#: Libellé du groupe des photographies sans valeur.
UNSPECIFIED = UNSPECIFIED_LABEL
#: Jeton de filtre de ce groupe (clé ``None``).
UNSPECIFIED_TOKEN = "\u2205"

#: Référence UTC pour le calcul de timestamps sans dépendre de ``mktime`` Windows.
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)

#: Libellés du rapport HTML pour les groupes de statut (pluriel, aligné sur
#: la barre d'état de l'application) ; le regroupement des codes vient de
#: ``STATUS_GROUP_OF_CODE`` / ``STATUS_GROUP_LABELS`` dans ``core.models``.
_HTML_STATUS_GROUP_LABELS: dict[str, str] = {
    "conserved": "Conservées",
    "rejected": "Rejetées",
    "unusable": "Non exploitables",
}
_STATUS_GROUP_ORDER: tuple[str, ...] = ("conserved", "rejected", "unusable")


def _status_group(code: str) -> str:
    """Groupe d'affichage d'un code de statut domaine."""
    return STATUS_GROUP_OF_CODE.get(code, code)


def _status_group_label(group: str) -> str:
    """Libellé du rapport HTML pour un groupe de statut."""
    return _HTML_STATUS_GROUP_LABELS.get(
        group, STATUS_GROUP_LABELS.get(group, group)
    )


def esc(value: Any) -> str:
    """Échappe un texte pour le HTML, y compris dans un attribut.

    ``value`` est d'abord converti en texte (``str``).
    """
    return html.escape(str(value), quote=True)


def _is_positive_finite(value: float | None) -> TypeGuard[float]:
    """Vrai si ``value`` est un nombre fini strictement positif."""
    return value is not None and math.isfinite(value) and value > 0


# ---------------------------------------------------------------------------
# Regroupements : jetons de filtre des barres, sélecteurs et lignes.
# ---------------------------------------------------------------------------


def group_token(key: Any) -> str:
    """Jeton texte injectif d'une clé de groupe.

    ``None`` donne ``UNSPECIFIED_TOKEN`` ; toute autre clé est sérialisée
    en JSON compact (chaînes entre guillemets, tuples sous forme de
    tableaux, types distincts), ce qui évite les collisions entre types,
    avec le jeton du groupe non renseigné et avec les séparateurs « | ».
    La même fonction sert aux barres, aux sélecteurs et aux lignes de la
    table : un clic filtre donc exactement le groupe affiché.
    """
    if key is None:
        return UNSPECIFIED_TOKEN
    return json.dumps(
        key,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )


def _extra_key_label(photo: PhotoRecord, kind: str) -> tuple[Any, str | None]:
    """Clé de groupe et libellé d'un critère supplémentaire.

    Retourne ``(None, None)`` si la valeur est absente, nulle ou non
    finie. Pour former la clé, l'ouverture est arrondie à 2 décimales et la
    vitesse à 6 ; si l'arrondi vaut ``0.0``, l'ouverture conserve sa valeur
    exacte et la vitesse est reformatée à 6 chiffres significatifs. Lève
    ``ValueError`` pour un critère inconnu.
    """
    if kind == "iso":
        return (photo.iso, f"{photo.iso}\u00a0ISO") if isinstance(photo.iso, int) and not isinstance(photo.iso, bool) and photo.iso > 0 else (None, None)
    if kind == "aperture":
        val = photo.aperture_f
        if not _is_positive_finite(val):
            return None, None
        key = round(val, 2)
        if key <= 0:
            key = val
        return key, fr_aperture(key)
    if kind == "shutter":
        val = photo.exposure_time_s
        if not _is_positive_finite(val):
            return None, None
        key = round(val, 6)
        if key <= 0:
            key = float(f"{val:.6g}")
        return key, fr_shutter(val)
    raise ValueError(f"Critère inconnu : {kind!r}")


def _row_key(photo: PhotoRecord, kind: str, rounding: float) -> Any:
    """Clé de groupe d'une photographie pour le critère ``kind``.

    ISO, ouverture et vitesse passent par ``_extra_key_label`` ; les
    autres critères par ``group_key`` (avec l'arrondi ``rounding``).
    """
    if kind in _EXTRA_KIND_KEYS:
        return _extra_key_label(photo, kind)[0]
    return group_key(photo, kind, rounding)


def build_extra_groups(photos: Iterable[PhotoRecord]) -> dict[str, tuple[ProfileGroup, ...]]:
    """Groupes ISO, ouvertures et vitesses, par valeur croissante.

    Retourne, pour chaque critère de ``EXTRA_KINDS``, les groupes dans
    l'ordre naturel croissant des valeurs ; le groupe « Non renseigné »
    (clé ``None``), s'il existe, est placé en dernier. La part est
    l'effectif rapporté au nombre total de photographies.
    """
    photos = tuple(photos)
    total = len(photos)
    result: dict[str, tuple[ProfileGroup, ...]] = {}
    for kind, _title in EXTRA_KINDS:
        counts: Counter = Counter()
        labels: dict[Any, str] = {}
        for photo in photos:
            key, label = _extra_key_label(photo, kind)
            counts[key] += 1
            if key is not None and label:
                labels.setdefault(key, label)
        groups = [
            ProfileGroup(kind, key, labels.get(key, UNSPECIFIED), count, count / total if total else 0.0)
            for key, count in counts.items()
        ]
        groups.sort(key=lambda g: (g.key is None, g.key if g.key is not None else 0))
        result[kind] = tuple(groups)
    return result


# ---------------------------------------------------------------------------
# Lignes de la table.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PhotoRow:
    """Une photographie telle que présentée dans la table du rapport."""

    photo: PhotoRecord
    #: Code de statut courant (``to_review`` si absent de ``statuses``).
    status_code: str
    #: Niveau (code) : le plus grave de ceux des règles qui la désignent
    #: (anomalies de photo et constats de lot seulement) ; ``none`` s'il
    #: n'y en a aucune.
    level: str
    #: Règles qui la désignent, hors profil, dans l'ordre du catalogue.
    rules: tuple[str, ...]
    #: Constats qui la désignent, hors profil, du plus grave au moins
    #: grave.
    findings: tuple[Finding, ...]
    #: Jeton de groupe pour chaque critère (voir ``group_token``).
    tokens: Mapping[str, str]

    @property
    def level_rank(self) -> int:
        """Rang de gravité de ``level`` (0 = le plus grave).

        Une photographie sans niveau passe après tous les niveaux.
        """
        return SEVERITY_RANK.get(self.level, len(SEVERITY_ORDER))


def _build_rows_and_levels(
    report: DatasetReport,
    statuses: Mapping[str, str],
    rounding: float = DEFAULT_FOCAL_ROUNDING_MM,
) -> tuple[list[PhotoRow], dict[str, str]]:
    """Construit les lignes triées et retourne également ``rule_levels``."""
    rules_by_photo, rule_levels = photo_findings_index(report.findings)
    findings_by_photo: dict[str, list[Finding]] = {}
    for finding in report.findings:
        if rule_category(finding.rule_id) is RuleCategory.PROFILE:
            continue
        for path in finding.affected_files:
            findings_by_photo.setdefault(path, []).append(finding)

    all_rule_ids = {rule_id for rule_list in rules_by_photo.values() for rule_id in rule_list}
    rule_rank = {rule_id: idx for idx, rule_id in enumerate(ordered_rule_ids(all_rule_ids))}
    default_rank = len(SEVERITY_ORDER)

    rows: list[PhotoRow] = []
    for photo in report.photos:
        path = photo.relative_path
        unique_rules = dict.fromkeys(rules_by_photo.get(path, ()))
        rules = tuple(sorted(unique_rules, key=lambda r: rule_rank.get(r, len(rule_rank))))
        level = NONE_LEVEL
        if rules:
            level = min(
                (rule_levels[r] for r in rules if r in rule_levels),
                key=lambda s: SEVERITY_RANK.get(s, default_rank),
                default=NONE_LEVEL,
            )
        found = sorted(
            findings_by_photo.get(path, ()),
            key=lambda f: SEVERITY_RANK.get(f.severity.value, default_rank),
        )
        rows.append(
            PhotoRow(
                photo=photo,
                status_code=statuses.get(path, "to_review"),
                level=level,
                rules=rules,
                findings=tuple(found),
                tokens={kind: group_token(_row_key(photo, kind, rounding)) for kind in ALL_KINDS},
            )
        )
    rows.sort(key=lambda r: (r.level_rank, r.photo.relative_path))
    return rows, rule_levels


def build_rows(
    report: DatasetReport,
    statuses: Mapping[str, str],
    rounding: float = DEFAULT_FOCAL_ROUNDING_MM,
) -> list[PhotoRow]:
    """Toutes les lignes, triées par niveau décroissant puis chemin.

    Le niveau d'une photographie est le plus grave de ceux des règles
    qui la désignent (anomalies de photo et constats de lot) ;
    ``NONE_LEVEL`` s'il n'y en a aucune. Le tri place le plus grave
    d'abord, les photographies sans niveau en dernier, puis suit le
    chemin relatif. ``statuses`` donne le statut par chemin
    (``to_review`` par défaut) ; ``rounding`` est transmis à
    ``group_key`` pour les jetons de groupe.

    Les constats sont indexés par chemin avant la boucle sur les
    photographies : le coût est proportionnel au nombre de couples
    (photo, constat), pas à son produit avec le nombre de photos.
    """
    rows, _ = _build_rows_and_levels(report, statuses, rounding)
    return rows


# ---------------------------------------------------------------------------
# Petits composants HTML.
# ---------------------------------------------------------------------------


def _pill(level: str, text: str | None = None) -> str:
    """Pastille de niveau : ``text``, sinon le libellé de ``level``."""
    label = text if text is not None else SEVERITY_LABELS.get(level, level)
    return f'<span class="pill {esc(level)}">{esc(label)}</span>'


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    """Effectif et mot accordé, séparés par une espace insécable.

    Le singulier sert pour 0 et 1 ; le pluriel est ``plural`` s'il est
    donné, sinon ``singular`` suivi d'un « s ».
    """
    word = singular if count <= 1 else (plural or singular + "s")
    return f"{count}\u00a0{word}"


def _fmt_datetime(value: datetime | None) -> str:
    """Date et heure ``AAAA-MM-JJ HH:MM:SS`` (avec décalage si ``offset-aware``) ; vide si ``None``."""
    if value is None:
        return ""
    base = value.strftime("%Y-%m-%d %H:%M:%S")
    if is_naive_datetime(value):
        return base
    offset = value.utcoffset()
    if offset is None:
        return base
    total_minutes = int(round(offset.total_seconds() / 60))
    sign = "+" if total_minutes >= 0 else "-"
    hours, minutes = divmod(abs(total_minutes), 60)
    return f"{base} {sign}{hours:02d}:{minutes:02d}"


def _datetime_sort_value(value: datetime | None) -> str:
    """Timestamp numérique en secondes (UTC si offset-aware, mural sinon) ; vide si ``None``."""
    if value is None:
        return ""
    if is_naive_datetime(value):
        utc_equiv = value.replace(tzinfo=UTC)
    else:
        utc_equiv = value.astimezone(UTC)
    return f"{(utc_equiv - _EPOCH_UTC).total_seconds():.6f}"


def _volume_text(total_bytes: int) -> str:
    """Volume en octets, formaté par ``fr_volume``."""
    return fr_volume(total_bytes)


# ---------------------------------------------------------------------------
# Sections.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Cartes de synthèse (mêmes identités que le tableau de bord de l'espace « 1. Analyse et vue globale »).
# ---------------------------------------------------------------------------

#: Infobulles des 9 cartes, alignées sur ``DashboardWidget._TOOLTIPS``.
_CARD_TOOLTIPS: dict[str, str] = {
    "total_files": (
        "Nombre total de fichiers présents directement à la racine du dossier "
        "(les sous-dossiers ne sont pas parcourus). Les fichiers non image sont "
        "ignorés."
    ),
    "images_supported": (
        "Photographies reconnues par l’analyse (formats décodables et formats "
        "RAW/HEIC lus par métadonnées). Les photographies illisibles sont "
        "verrouillées en « Non exploitable » et seront déplacées vers "
        "_Rejected/Unreadable/."
    ),
    "volume": (
        "Taille cumulée des photographies analysées (y compris illisibles). "
        "Les fichiers non image sont ignorés."
    ),
    "date_range": (
        "Étendue des dates de prise de vue EXIF (DateTimeOriginal), en séparant "
        "dates locales et dates avec fuseau horaire. Signale aussi les "
        "photographies sans date et les horloges suspectes (année ≤ 2000 ou "
        "date future)."
    ),
    "gps": (
        "Part des photographies disposant de coordonnées GPS exploitables. "
        "L’absence de GPS n’est pas une erreur ; les coordonnées invalides "
        "(ex. 0, 0) sont signalées à part."
    ),
    "formats": (
        "Répartition des photographies par format détecté, triée du plus "
        "fréquent au plus rare. Il est préférable d’éviter de mélanger "
        "plusieurs formats (ex. JPEG + RAW) dans un même lot. Cliquez sur "
        "un format pour filtrer la table."
    ),
    "cameras": (
        "Nombre de boîtiers, d’objectifs et de groupes de focales distincts "
        "dans le jeu de photos. Des appareils ou des focales multiples "
        "imposent généralement des groupes d’étalonnage séparés dans Metashape "
        "et allongent le temps de calcul."
    ),
    "metadata": (
        "Photographies dont au moins l’appareil, la focale ou la date de prise "
        "de vue est lisible. GPS et exposition ne sont pas comptés."
    ),
    "findings": (
        "Signalements par règles d’analyse, répartis selon trois niveaux de "
        "gravité : « Problématique », « Avertissement » et « Attention ». "
        "Ces compteurs additionnent les signalements par photographie, un "
        "sous-ensemble de photographies ou l'ensemble du dataset."
    ),
}


def _stat_card(
    key: str,
    title: str,
    main: str,
    details: Sequence[str] = (),
    *,
    hint: str = "",
) -> str:
    """Carte de synthèse : titre, valeur principale et détails optionnels.

    ``main`` et ``details`` sont du HTML déjà échappé par l'appelant ;
    ``key``, ``title`` et ``hint`` sont échappés ici. ``key`` reprend la clé
    de la carte correspondante du tableau de bord (``data-card``).
    """
    title_attr = f' title="{esc(hint)}"' if hint else ""
    details_html = (
        '<details class="stat-details"><summary>Détails</summary>'
        '<ul class="stat-list">'
        + "".join(f"<li>{item}</li>" for item in details)
        + "</ul></details>"
        if details
        else ""
    )
    return (
        f'<div class="card stat" data-card="{esc(key)}"{title_attr}>'
        f"<h3>{esc(title)}</h3>"
        f'<div class="stat-main">{main}</div>'
        f"{details_html}</div>"
    )


def _stat_filter_button(kind: str, group: ProfileGroup) -> str:
    """Bouton de filtrage de la table pour un groupe (JS ``data-kind``)."""
    meta = f"{group.count} \u00b7 {fr_percent(group.share)}"
    return (
        f'<button type="button" class="stat-link" data-kind="{esc(kind)}" '
        f'data-key="{esc(group_token(group.key))}" aria-pressed="false" '
        f'title="Filtrer la table sur ce groupe">'
        f'<span class="lab">{esc(group.label)}</span>'
        f'<span class="num">{esc(meta)}</span></button>'
    )


def _stat_group_items(
    title: str, kind: str, groups: Sequence[ProfileGroup]
) -> list[str]:
    """Bloc de détail « catégorie + boutons de filtres » d'une carte."""
    if not groups:
        return []
    buttons = "".join(_stat_filter_button(kind, group) for group in groups)
    return [f'<span class="stat-k">{esc(title)}</span><div>{buttons}</div>']


def _summary_cards(
    report: DatasetReport,
    groups: Mapping[str, Sequence[ProfileGroup]],
    equipment_facts: EquipmentFacts | None,
    *,
    has_timeline: bool = False,
    temporal_html: str = "",
) -> str:
    """Les 9 cartes de synthèse, dans l'ordre du tableau de bord.

    Chaque carte reprend le titre et la métrique principale de
    ``DashboardWidget`` ; le rapport HTML les enrichit de détails (couleurs
    sémantiques, pourcentages, sous-compteurs, filtres de table cliquables)
    sans jamais afficher de coordonnées GPS. ``temporal_html`` (paragraphe
    narratif « Plage temporelle ») est placé dans les détails repliés de la
    carte « Plage temporelle ».
    """
    summary = report.summary
    photos = report.photos
    total_photos = len(photos)

    # 1. Fichiers détectés.
    ignored = summary.non_image_files_ignored
    total_files_main = str(summary.total_files_detected)
    if ignored > 0:
        plural = "s" if ignored > 1 else ""
        total_files_main += (
            ' <span class="stat-muted stat-sub">'
            f"(dont {ignored} non image{plural} ignoré{plural})</span>"
        )
    total_files_details: list[str] = []
    if report.ignored_files:
        names = list(report.ignored_files)
        shown = " \u00b7 ".join(
            f"<code>{esc(name)}</code>" for name in names[:MAX_FILES_LISTED]
        )
        rem = len(names) - MAX_FILES_LISTED
        more = (
            ' <span class="stat-muted">… et '
            f"{_plural(rem, 'autre fichier ignoré', 'autres fichiers ignorés')}</span>"
            if rem > 0
            else ""
        )
        total_files_details.append(
            f'<span class="stat-k">Fichiers ignorés ({len(names)})</span>'
            '<span class="stat-muted stat-note">Non analysés '
            "(non-images, liens non suivis ou entrées non régulières)</span>"
            f'<div class="stat-ignored">{shown}{more}</div>'
        )

    # 2. Photographies analysées.
    supported = summary.images_supported
    photos_main = str(supported)
    if summary.unreadable_files > 0:
        count = summary.unreadable_files
        plural = "s" if count > 1 else ""
        photos_main += (
            ' <span class="stat-bad stat-sub">'
            f"(dont {count} illisible{plural})</span>"
        )
    photos_details: list[str] = []
    if supported or summary.unreadable_files:
        readable = max(supported - summary.unreadable_files, 0)
        photos_details.append(
            f"{readable} exploitable{'s' if readable > 1 else ''} (lecture OK)"
        )
    # ``report.photos`` est trié par ``relative_path`` : aucun tri à refaire.
    unreadable = [
        photo.relative_path
        for photo in photos
        if photo.read_result is ReadResult.UNREADABLE
    ]
    if unreadable:
        scroll_class = (
            " stat-unreadable-scroll"
            if len(unreadable) > UNREADABLE_SCROLL_THRESHOLD
            else ""
        )
        unreadable_names = "".join(
            f"<code>{esc(name)}</code>" for name in unreadable
        )
        photos_details.append(
            f'<span class="stat-k">Fichiers illisibles ({len(unreadable)})</span>'
            '<span class="stat-muted stat-note">Verrouillés « Non exploitables », '
            "déplacés vers _Rejected/Unreadable/ à la préparation</span>"
            '<button type="button" class="linkbtn js-only stat-unreadable-btn" '
            'data-rule-btn="unreadable_file" aria-pressed="false">'
            "Voir dans la table</button>"
            f'<div class="stat-unreadable{scroll_class}">{unreadable_names}</div>'
        )

    # 3. Volume des photographies analysées.
    volume_main = esc(_volume_text(summary.total_volume_bytes))
    volume_details: list[str] = []
    if summary.total_volume_bytes > 0 and supported > 0:
        average = round(summary.total_volume_bytes / supported)
        if average > 0:
            volume_details.append(
                f"Soit {esc(_volume_text(average))} par photographie en moyenne"
            )

    # 4. Plage temporelle.
    split = split_time_sessions(photos)
    date_main = format_time_range(photos)
    date_details: list[str] = []
    if temporal_html:
        date_details.append(
            f'<div class="stat-narrative">{temporal_html}</div>'
        )
    if split.naive_count and split.aware_count:
        date_details.append(
            f"Bases : {split.naive_count} sans fuseau / "
            f"{split.aware_count} avec fuseau"
        )
    if has_timeline:
        date_details.append('<a href="#chronologie">Voir la chronologie</a>')

    # 5. Couverture GPS.
    gps_groups = {group.key: group for group in groups.get("gps", ())}
    gps_ok = gps_groups["usable"].count if "usable" in gps_groups else 0
    gps_incomplete = (
        gps_groups["incomplete"].count if "incomplete" in gps_groups else 0
    )
    if gps_ok == 0 and gps_incomplete == 0:
        gps_main = '<span class="stat-muted">Aucune</span>'
    else:
        percent = round(gps_ok * 100 / total_photos)
        if gps_incomplete == 0:
            gps_main = f"{gps_ok} / {total_photos} ({percent}\u00a0%)"
        else:
            plural = "s" if gps_incomplete > 1 else ""
            gps_main = (
                f"{gps_ok} "
                f'<span class="stat-warn">(+ {gps_incomplete} invalide{plural})</span>'
                f" / {total_photos} ({percent}\u00a0%)"
            )
    gps_details = [
        _stat_filter_button("gps", gps_groups[key])
        for key in ("usable", "incomplete", "absent")
        if key in gps_groups and gps_groups[key].count
    ]

    # 6. Formats rencontrés.
    format_groups = list(groups.get("format", ()))
    known_formats = [group for group in format_groups if group.key is not None]
    missing_format = sum(
        group.count for group in format_groups if group.key is None
    )
    if not known_formats:
        formats_main = "—"
    elif len(known_formats) == 1 and missing_format == 0:
        group = known_formats[0]
        formats_main = f"{esc(group.label)} ({group.count})"
    else:
        formats_main = ", ".join(
            f'<button type="button" class="linkbtn" data-kind="format" '
            f'data-key="{esc(group_token(group.key))}" aria-pressed="false" '
            f'title="Filtrer la table sur ce format">'
            f"{esc(group.label)} ({group.count})</button>"
            for group in known_formats
        ) or "—"
    formats_details = [
        _stat_filter_button("format", group) for group in format_groups
    ]

    # 7. Appareils | objectifs | focales.
    camera_groups = [
        group for group in groups.get("camera", ()) if group.key is not None
    ]
    lens_groups = [
        group for group in groups.get("lens", ()) if group.key is not None
    ]
    focal_groups = [
        group for group in groups.get("focal", ()) if group.key is not None
    ]
    camera_count = len(camera_groups)
    lens_count = len(lens_groups)
    focal_count = len(focal_groups)
    camera_text = f"{camera_count} appareil" + ("s" if camera_count > 1 else "")
    lens_text = f"{lens_count} objectif" + ("s" if lens_count > 1 else "")
    if focal_count == 0:
        focal_text = ', <span class="stat-muted">focale non renseignée</span>'
    elif focal_count == 1:
        focal_text = f", focale {esc(fr_number(float(focal_groups[0].key)))} mm"
    else:
        focal_text = (
            f', <span class="stat-warn">{focal_count} focales (mixtes)</span>'
        )
    cameras_main = f"{camera_text}, {lens_text}{focal_text}"
    cameras_details = [
        *_stat_group_items("Appareils", "camera", camera_groups),
        *_stat_group_items("Objectifs", "lens", lens_groups),
        *_stat_group_items("Focales", "focal", focal_groups),
    ]

    # 8. Métadonnées présentes (définition du tableau de bord).
    with_metadata = sum(
        1 for photo in photos if has_summary_metadata(photo)
    )
    percent = round(with_metadata * 100 / total_photos) if total_photos else 0
    metadata_main = (
        f"{with_metadata} / {total_photos} photographies ({percent} %)"
    )
    metadata_details: list[str] = []
    if total_photos:
        metadata_details.extend(
            (
                f"Appareil : {sum(1 for p in photos if p.camera_label)} / {total_photos}",
                f"Focale : {sum(1 for p in photos if p.focal_length_mm)} / {total_photos}",
                f"Date de prise de vue : {sum(1 for p in photos if p.datetime_original)} / {total_photos}",
            )
        )
    if equipment_facts is not None:
        metadata_details.append(
            "Équipement et exposition (hors date) : "
            f"{equipment_facts.described} / {equipment_facts.total}"
        )
    metadata_details.append(
        '<span class="stat-muted">Appareil, focale ou date de prise de vue '
        "(hors GPS et exposition).</span>"
    )

    # 9. Signalements.
    severity_counts = report.counts_by_severity()
    finding_levels = tuple(
        level for level in SEVERITY_ORDER if level != Severity.INFORMATION.value
    )
    finding_parts: list[str] = []
    for index, level in enumerate(finding_levels):
        count = severity_counts.get(level, 0)
        label = SEVERITY_LABELS.get(level, level)
        cls = f"sev {level}" + (" zero" if count == 0 else "")
        separator = "," if index < len(finding_levels) - 1 else ""
        finding_parts.append(
            f'<span class="{esc(cls)}">{esc(label)} : {count}{separator}</span>'
        )
    findings_main = " ".join(finding_parts)
    findings_details: list[str] = []
    by_category = Counter(
        rule_category(finding.rule_id) for finding in report.findings
    )
    category_parts = []
    for category, singular, plural_label in (
        (RuleCategory.PHOTO, "constat de photo", "constats de photo"),
        (RuleCategory.SUBSET, "constat de lot", "constats de lot"),
        (RuleCategory.PROFILE, "constat de profil", "constats de profil"),
    ):
        count = by_category.get(category, 0)
        if count:
            category_parts.append(_plural(count, singular, plural_label))
    if category_parts:
        findings_details.append(" \u00b7 ".join(category_parts))
    information_count = severity_counts.get(Severity.INFORMATION.value, 0)
    if information_count:
        plural = "s" if information_count > 1 else ""
        findings_details.append(
            '<span class="stat-muted">'
            f"Information : {information_count} constat{plural} "
            "(hors compteurs ci-dessus)</span>"
        )
    duplicates = [
        finding for finding in report.findings if finding.rule_id == "duplicate_exact"
    ]
    if duplicates:
        files = len(
            {path for finding in duplicates for path in finding.affected_files}
        )
        findings_details.append(
            "Doublons exacts : "
            f"{_plural(len(duplicates), 'groupe')} \u2014 "
            f"{_plural(files, 'fichier concerné', 'fichiers concernés')}"
        )
    findings_details.append(
        '<a href="#signalements-photographies">Signalements des photographies</a>'
        ' \u00b7 <a href="#profil">Profil du dataset</a>'
    )

    cards = (
        _stat_card(
            "total_files",
            "Fichiers détectés",
            total_files_main,
            total_files_details,
            hint=_CARD_TOOLTIPS["total_files"],
        ),
        _stat_card(
            "images_supported",
            "Photographies analysées",
            photos_main,
            photos_details,
            hint=_CARD_TOOLTIPS["images_supported"],
        ),
        _stat_card(
            "volume",
            "Volume des photographies analysées",
            volume_main,
            volume_details,
            hint=_CARD_TOOLTIPS["volume"],
        ),
        _stat_card(
            "date_range",
            "Plage temporelle",
            date_main,
            date_details,
            hint=_CARD_TOOLTIPS["date_range"],
        ),
        _stat_card(
            "gps",
            "Couverture GPS",
            gps_main,
            gps_details,
            hint=_CARD_TOOLTIPS["gps"],
        ),
        _stat_card(
            "formats",
            "Formats rencontrés",
            formats_main,
            formats_details,
            hint=_CARD_TOOLTIPS["formats"],
        ),
        _stat_card(
            "cameras",
            "Appareils | objectifs | focales",
            cameras_main,
            cameras_details,
            hint=_CARD_TOOLTIPS["cameras"],
        ),
        _stat_card(
            "metadata",
            "Métadonnées présentes",
            metadata_main,
            metadata_details,
            hint=_CARD_TOOLTIPS["metadata"],
        ),
        _stat_card(
            "findings",
            "Signalements",
            findings_main,
            findings_details,
            hint=_CARD_TOOLTIPS["findings"],
        ),
    )
    return f'<div class="cards summary-cards">{"".join(cards)}</div>'


# Mise en forme des paragraphes narratifs de ``report_generator`` : les
# clauses d'exposition (ouvertures, sensibilités, vitesses) sont
# reconnues par expressions régulières, puis séparées de l'équipement.

# Puce des paragraphes narratifs.
_NARRATIVE_BULLET = "\u25b6"
# Phrase de synthèse des rejets ajoutée par ``narrative_paragraph_1()`` :
# retirée des détails de la carte « Plage temporelle » (hors sujet).
_REJECTED_SUMMARY_RE = re.compile(
    r"^\d+\s+photos?\s+(?:est|sont)\s+rejetées?\.$"
)
# Phrase des photographies sans date, enrichie du nombre de photographies
# avec date dans les détails de la carte « Plage temporelle ».
_UNDATED_SUMMARY_RE = re.compile(
    r"^(\d+)\s+photographies?\s+sans date\.$"
)
# Début d'une clause d'exposition (forme plurielle, partagée ou
# singulière avec couverture explicite).
_EXPOSURE_START_PATTERN = (
    r"(?:les\s+ouvertures|les\s+sensibilités|les\s+vitesses\s+d['’]obturation"
    r"|une\s+seule\s+ouverture|une\s+seule\s+sensibilité|une\s+seule\s+vitesse\s+d['’]obturation"
    r"|l['’]ouverture\s+est\s+de|la\s+sensibilité\s+est\s+de"
    r"|la\s+vitesse\s+d['’]obturation\s+est\s+de)\b"
)
# Séparateur (« ; » ou « . », groupe 1) qui précède une clause
# d'exposition.
_EXPOSURE_CLAUSE_SPLIT_RE = re.compile(
    r"\s*([;.])\s*(?=" + _EXPOSURE_START_PATTERN + r")",
    flags=re.IGNORECASE,
)
# Texte qui commence par une clause d'exposition.
_EXPOSURE_START_RE = re.compile(
    r"^" + _EXPOSURE_START_PATTERN,
    flags=re.IGNORECASE,
)
# En-tête « N modèles de caméra ont été utilisés : » ou « N modèles de
# caméra renseignés (couverture) : » (N ≥ 2, groupe 1), suivi d'espaces.
_PLURAL_CAMERAS_RE = re.compile(
    r"(\b(?:[2-9]|[1-9]\d+)\s+modèles?\s+de\s+caméras?\s+"
    r"(?:ont\s+été\s+utilisés?|renseignés?\s*\([^)]*\))\s*:)\s+",
)
# Plages « s'échelonnent de A à B » (groupes 1 et 2 : bornes) pour
# l'ouverture, puis la sensibilité et la vitesse d'obturation.
_APERTURE_RANGE_RE = re.compile(
    r"^(?:les\s+)?ouvertures\s+s['’]échelonnent\s+de\s+(.+?)\s+à\s+(.+?)\s*$",
    flags=re.IGNORECASE,
)
_ISO_RANGE_RE = re.compile(
    r"^(?:les\s+)?sensibilités\s+s['’]échelonnent\s+de\s+(.+?)(?:\s+ISO)?\s+à\s+(.+?)\s+ISO\s*$",
    flags=re.IGNORECASE,
)
_SHUTTER_RANGE_RE = re.compile(
    r"^(?:les\s+)?vitesses\s+d['’]obturation\s+s['’]échelonnent\s+de\s+(.+?)\s+à\s+(.+?)\s*$",
    flags=re.IGNORECASE,
)


def _norm_space(value: str) -> str:
    """Réduit toute suite de blancs (dont insécables) à une espace."""
    return " ".join(value.split())


def _format_exposure_clause(clause: str) -> str:
    """Reformule une clause d'ouverture, de sensibilité ou de vitesse.

    Une plage « de A à B » aux bornes égales (espaces normalisés)
    devient « une seule … A est partagée par toutes les
    photographies » ; une plage aux bornes différentes est réécrite
    sous sa forme canonique. Le générateur ne produit une plage égale
    que lorsque toutes les photographies sont renseignées : en
    couverture partielle, il émet directement la forme « partagée par
    les N photographies renseignées sur M », laissée inchangée ici.
    Toute autre clause est retournée telle quelle.
    """
    match = _APERTURE_RANGE_RE.match(clause)
    if match:
        low, high = match.group(1).strip(), match.group(2).strip()
        if _norm_space(low) == _norm_space(high):
            return f"une seule ouverture {low} est partagée par toutes les photographies"
        return f"les ouvertures s'échelonnent de {low} à {high}"

    match = _ISO_RANGE_RE.match(clause)
    if match:
        low, high = match.group(1).strip(), match.group(2).strip()
        if _norm_space(low) == _norm_space(high):
            return f"une seule sensibilité {low} ISO est partagée par toutes les photographies"
        return f"les sensibilités s'échelonnent de {low} à {high} ISO"

    match = _SHUTTER_RANGE_RE.match(clause)
    if match:
        low, high = match.group(1).strip(), match.group(2).strip()
        if _norm_space(low) == _norm_space(high):
            return f"une seule vitesse d'obturation {low} est partagée par toutes les photographies"
        return f"les vitesses d'obturation s'échelonnent de {low} à {high}"

    return clause


# Retrait (quatre espaces insécables) des lignes de clauses d'exposition
# suivantes dans un paragraphe narratif.
_EXPOSURE_CONTINUATION_PREFIX = "&nbsp;" * 4
# Couverture parentérale finale d'une clause d'exposition :
# « (87 photographies renseignées sur 155) ».
_EXPOSURE_COVERAGE_RE = re.compile(
    r"\s+\((\d+\s+photographies?\s+renseignées?\s+sur\s+\d+)\)\s*$"
)


def _format_exposure_block(exposure_text: str) -> str:
    """Met en forme un bloc de clauses d'exposition (texte brut).

    Le point final éventuel est mis de côté, les clauses séparées par
    « ; » sont reformulées par ``_format_exposure_clause`` puis jointes
    par « ; », la première lettre passe en majuscule et le point final
    est rétabli. Retourne ``""`` si le texte est vide.
    """
    text = exposure_text.strip()
    if not text:
        return ""
    has_period = text.endswith(".")
    body = text[:-1].rstrip() if has_period else text
    clauses = [_format_exposure_clause(c.strip()) for c in re.split(r"\s*;\s*", body) if c.strip()]
    if not clauses:
        return text
    joined = " ; ".join(clauses)
    joined = joined[0].upper() + joined[1:]
    return f"{joined}." if has_period else joined


def _format_exposure_html(exposure_text: str) -> str:
    """Met en forme un bloc d'exposition en HTML, une clause par ligne.

    Chaque clause séparée par « ; » est échappée puis placée sur sa propre
    ligne ; les lignes suivant la première sont précédées de quatre espaces
    insécables pour s'aligner sous le texte qui suit la puce ``▶``. Le point
    final éventuel n'est porté que par la dernière clause. Retourne ``""``
    si le texte est vide.
    """
    text = exposure_text.strip()
    if not text:
        return ""
    has_period = text.endswith(".")
    body = text[:-1].rstrip() if has_period else text
    clauses = [
        _format_exposure_clause(clause.strip())
        for clause in re.split(r"\s*;\s*", body)
        if clause.strip()
    ]
    if not clauses:
        return esc(text)
    clauses = [clause[0].upper() + clause[1:] for clause in clauses]
    rendered: list[str] = []
    for index, clause in enumerate(clauses):
        if index == len(clauses) - 1:
            punctuation = "." if has_period else ""
        else:
            punctuation = " ;"
        coverage_match = _EXPOSURE_COVERAGE_RE.search(clause)
        if coverage_match:
            main = clause[: coverage_match.start()].rstrip()
            coverage = coverage_match.group(1)
            rendered.append(
                f'{esc(main)} <span class="muted">- ({esc(coverage)})'
                f"{punctuation}</span>"
            )
        else:
            rendered.append(f"{esc(clause)}{punctuation}")
    return ("<br>" + _EXPOSURE_CONTINUATION_PREFIX).join(rendered)


# Étiquette de session mise en gras dans les narratifs (« Session 1 »).
_SESSION_LABEL_RE = re.compile(r"\bSession (\d+)\b")


def _esc_narrative(text: str) -> str:
    """Échappe un texte narratif, en convertissant retours et sessions.

    Un saut de ligne suivi d'espaces d'indentation (par exemple quatre
    espaces avant chaque ``Session N`` suivante) devient ``<br>`` suivi
    d'autant de ``&nbsp;`` afin que l'alignement survive au HTML.
    """
    escaped = esc(text).replace("\r\n", "\n").replace("\r", "\n")
    escaped = re.sub(
        r"^Plage temporelle(?=\n|$)",
        "<strong>Plage temporelle</strong>",
        escaped,
        count=1,
    )
    escaped = re.sub(
        r"\n([ \t]*)",
        lambda match: "<br>" + "&nbsp;" * len(match.group(1)),
        escaped,
    )
    return _SESSION_LABEL_RE.sub(r"<strong>Session \1</strong>", escaped)


def _format_equipment_html(equipment_text: str, separator: str | None = None) -> str:
    """Texte d'équipement échappé, en HTML.

    Avec ``separator`` valant « ; » ou « . », la ponctuation finale est
    remplacée par « ; » ou « . ». Si le texte contient un en-tête « N modèles
    de caméra ont été utilisés : » ou « N modèles de caméra renseignés
    (couverture) : » (N ≥ 2), un saut de ligne ``<br>`` le sépare de la liste
    des modèles. Les retours à la ligne du texte narratif deviennent aussi des
    ``<br>``.
    """
    text = equipment_text.strip()
    if separator == ";":
        text = text.rstrip(" \t\r\n\u00a0;.") + " ;"
    elif separator == ".":
        text = text.rstrip(" \t\r\n\u00a0;.") + "."
    parts = _PLURAL_CAMERAS_RE.split(text, maxsplit=1)
    if len(parts) == 3:
        prefix, header, rest = parts
        return f"{_esc_narrative(prefix + header)}<br>{_esc_narrative(rest)}"
    return _esc_narrative(text)


def _split_temporal_narratives(
    narratives: Sequence[str],
) -> tuple[list[str], list[str]]:
    """Sépare le(s) paragraphe(s) « Plage temporelle » des autres.

    Le paragraphe temporel est rendu dans les détails repliés de la carte
    « Plage temporelle » ; les autres restent rendus sous les cartes du
    tableau de bord.
    """
    temporal: list[str] = []
    others: list[str] = []
    for raw in narratives:
        text = raw.strip()
        if text.startswith(_NARRATIVE_BULLET):
            text = text[1:].strip()
        if text.startswith("Plage temporelle"):
            temporal.append(raw)
        else:
            others.append(raw)
    return temporal, others


def _render_temporal_narrative(
    narratives: Sequence[str], *, dated_count: int = 0
) -> str:
    """Rend le contenu « Plage temporelle » dans les détails de la carte.

    Retire l'en-tête ``Plage temporelle`` et la puce ``▶``, met chaque
    phrase complémentaire sur sa propre ligne et conserve les étiquettes
    ``Session N`` en gras ainsi que l'échappement HTML. La phrase
    ``N photographies sans date.`` devient
    ``M photographies avec date. N sans date.`` quand ``dated_count`` est
    positif ; la phrase des rejets est exclue.
    """

    def _with_dated_count(part: str) -> str:
        match = _UNDATED_SUMMARY_RE.match(part)
        if match is None or dated_count <= 0:
            return part
        noun = "photographie" if dated_count == 1 else "photographies"
        return f"{dated_count} {noun} avec date. {match.group(1)} sans date."

    blocks: list[str] = []
    for raw in narratives:
        text = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
        if text.startswith(_NARRATIVE_BULLET):
            text = text[1:].strip()
        lines = text.split("\n")
        if lines and lines[0].strip() == "Plage temporelle":
            lines = lines[1:]
        display_lines: list[str] = []
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            if line[:1].isspace():
                display_lines.append(_with_dated_count(stripped))
            else:
                display_lines.extend(
                    _with_dated_count(part)
                    for part in re.split(r"(?<=\.)\s+", stripped)
                    if part and not _REJECTED_SUMMARY_RE.match(part)
                )
        content = "\n".join(display_lines)
        if content:
            blocks.append(f"<p>{_esc_narrative(content)}</p>")
    return "".join(blocks)


def _render_narratives(narratives: Sequence[str]) -> str:
    """Met en forme les narratifs non temporels en points « ▶ » distincts.

    Chaque narratif perd sa puce initiale éventuelle ; les narratifs
    vides sont ignorés. Un texte qui commence par une clause
    d'exposition forme un seul point. Sinon, il est coupé avant la
    première clause d'exposition (ouvertures, sensibilités, vitesses) en
    deux points, équipement puis exposition ; sans clause d'exposition,
    il reste un seul point d'équipement. Retourne les paragraphes
    ``<p>`` concaténés (texte échappé), ou une chaîne vide.
    """
    paragraphs: list[str] = []
    for raw in narratives:
        text = raw.strip()
        if text.startswith(_NARRATIVE_BULLET):
            text = text[1:].strip()
        if not text:
            continue
        if _EXPOSURE_START_RE.match(text):
            expo_html = _format_exposure_html(text)
            if expo_html:
                paragraphs.append(f"<p>{_NARRATIVE_BULLET} {expo_html}</p>")
            continue
        split_match = _EXPOSURE_CLAUSE_SPLIT_RE.search(text)
        if split_match:
            equip_text = text[: split_match.start()]
            sep = split_match.group(1)
            expo_text = text[split_match.end() :]
            if equip_text.strip():
                paragraphs.append(f"<p>{_NARRATIVE_BULLET} {_format_equipment_html(equip_text, sep)}</p>")
            expo_html = _format_exposure_html(expo_text)
            if expo_html:
                paragraphs.append(f"<p>{_NARRATIVE_BULLET} {expo_html}</p>")
        else:
            paragraphs.append(f"<p>{_NARRATIVE_BULLET} {_format_equipment_html(text)}</p>")
    return "".join(paragraphs)


def _coverage_title(count: int, total: int) -> str:
    noun = "photographie renseignée" if count == 1 else "photographies renseignées"
    return f"{count} {noun} sur {total}"


def _render_equipment_facts(equipment_facts: EquipmentFacts) -> str:
    """Bloc « Information d’exposition » de la fiche structurée du rapport HTML.

    Seul ce bloc est rendu sous les cartes du tableau de bord : le titre
    « Équipement et exposition », la phrase de synthèse et le sous-groupe
    ``Équipement`` (Appareils, Objectifs, Focales) sont omis. Le rendu
    reprend le style graphique de « Photographies par niveau » : barre de
    couverture uniforme, puis cartes arrondies à liseré coloré (effectif
    renseigné, libellé, pourcentage de couverture et plage de valeurs).
    Retourne ``""`` s'il n'y a aucune exposition.
    """
    facts = equipment_facts.exposure
    if not facts:
        return ""
    cards: list[str] = []
    for fact in facts:
        title = _coverage_title(fact.covered, fact.total)
        share = fact.covered / fact.total if fact.total else 0.0
        cards.append(
            f'<div class="expo-card" title="{esc(title)}">'
            '<div class="expo-head">'
            f'<span class="expo-label">{esc(fact.label)}</span>'
            f'<span class="expo-count">{fact.covered}</span>'
            f'<span class="expo-share">{esc(fr_percent(share))}</span>'
            "</div>"
            f'<div class="expo-value">{esc(fact.value)}</div>'
            "</div>"
        )
    return (
        '<div class="equipment">'
        '<h3 class="equip-group">Information d\u2019exposition</h3>'
        '<div class="levelbar expo-bar" aria-hidden="true"></div>'
        f'<div class="expo-cards">{"".join(cards)}</div>'
        "</div>"
    )


def _section_dashboard(
    report: DatasetReport,
    groups: Mapping[str, Sequence[ProfileGroup]],
    equipment_facts: EquipmentFacts | None,
    *,
    has_timeline: bool = False,
    temporal_html: str = "",
    summary_html: str = "",
) -> str:
    """Section « Tableau de bord » : les 9 cartes puis le contenu de synthèse.

    Alignée sur ``DashboardWidget`` (voir ``_summary_cards``) ; sous les
    cartes viennent les narratifs non temporels et le bloc « Information
    d'exposition ». La section « Signalements des photographies » suit.
    """
    cards_html = _summary_cards(
        report,
        groups,
        equipment_facts,
        has_timeline=has_timeline,
        temporal_html=temporal_html,
    )
    summary_block = (
        f'<div class="narrative">{summary_html}</div>' if summary_html else ""
    )
    return (
        '<section id="tableau-de-bord"><h2>Tableau de bord</h2>'
        f"{cards_html}{summary_block}</section>"
    )


def _render_summary_content(
    narratives: Sequence[str],
    equipment_facts: EquipmentFacts | None,
) -> str:
    """Contenu ajouté sous les cartes du tableau de bord.

    Paragraphes narratifs non temporels, puis bloc « Information
    d'exposition » de la fiche équipement/exposition si ``equipment_facts``
    fournit des lignes d'exposition. La répartition des photographies par
    niveau est une phrase linéaire placée à la fin de la section
    « Signalements des photographies », après les blocs par règle et juste
    avant les signalements les plus fréquents ; les fichiers ignorés sont
    dans les détails de la carte « Fichiers détectés ».
    """
    content = _render_narratives(narratives)
    if equipment_facts is not None:
        content += _render_equipment_facts(equipment_facts)
    return content


def _level_distribution_phrase(rows: Sequence[PhotoRow]) -> str:
    """Phrase linéaire de répartition des photographies par niveau.

    Compte chaque photographie selon le niveau de son signalement le plus
    grave (hors profil) ; n'affiche que les niveaux présents, du plus grave
    au moins grave, puis « Sans signalement ».
    """
    counts = Counter(row.level for row in rows)
    total = len(rows)
    order = [*SEVERITY_ORDER, NONE_LEVEL]
    items: list[str] = []
    for code in order:
        count = counts.get(code, 0)
        if not count:
            continue
        label = LEVEL_NONE_LABEL if code == NONE_LEVEL else SEVERITY_LABELS[code]
        share = fr_percent(count / total if total else 0)
        items.append(f"{esc(label)} : {_plural(count, 'photo')} ({share})")
    if not items:
        return ""
    return (
        '<p class="muted">Photographies par niveau\u00a0: '
        + " \u00b7 ".join(items)
        + ".</p>"
    )


def _section_examine(
    report: DatasetReport,
    rule_levels: Mapping[str, str],
    rows: Sequence[PhotoRow],
) -> str:
    """Section « Signalements des photographies » : un bloc dépliable par règle.

    Seuls les constats hors profil sont repris, du plus grave au moins
    grave puis dans l'ordre du catalogue ; ``rule_levels`` donne le
    niveau de chaque règle (avec repli sur le maximum des constats) et
    le compteur le nombre de photographies distinctes désignées. Chaque
    bloc contient la première recommandation non vide, un bouton de
    filtrage (``js-only``, si des fichiers sont affectés) et au plus
    ``MAX_FILES_LISTED`` éléments : un par photographie pour les
    constats de photo, un par constat de lot avec 8 fichiers listés au
    plus. Sans signalement, un message le dit. La section se termine par
    la phrase « Photographies par niveau » puis les 4 signalements hors
    profil désignant le plus de photographies (à égalité, par identifiant
    de règle).
    """
    levels_html = _level_distribution_phrase(rows)
    by_rule: dict[str, list[Finding]] = {}
    for finding in report.findings:
        if rule_category(finding.rule_id) is not RuleCategory.PROFILE:
            by_rule.setdefault(finding.rule_id, []).append(finding)
    head = (
        '<section id="signalements-photographies">'
        '<h2>Signalements des photographies</h2>'
        '<p class="muted">Anomalies propres à une photographie et constats de lot qui désignent un '
        "sous-ensemble de photographies, du plus grave au moins grave. Un niveau n\u2019est jamais "
        "une décision d\u2019exclusion.</p>"
    )
    if not by_rule:
        return (
            head
            + '<p class="empty">Aucun signalement de photo ou de lot.</p>'
            + levels_html
            + "</section>"
        )

    default_rank = len(SEVERITY_ORDER)

    def level_of(rule_id: str) -> str:
        if rule_id in rule_levels:
            return rule_levels[rule_id]
        return min(
            (f.severity.value for f in by_rule[rule_id]),
            key=lambda s: SEVERITY_RANK.get(s, default_rank),
        )

    effective_levels = {rule_id: level_of(rule_id) for rule_id in by_rule}
    position = {rule_id: i for i, rule_id in enumerate(ordered_rule_ids(by_rule))}
    ordered = sorted(
        by_rule,
        key=lambda r: (SEVERITY_RANK.get(effective_levels[r], default_rank), position[r]),
    )
    blocks: list[str] = []
    for rule_id in ordered:
        findings = by_rule[rule_id]
        level = effective_levels[rule_id]
        photos = sorted({p for f in findings for p in f.affected_files})
        recommendation = next((f.recommendation for f in findings if f.recommendation), "")
        reco_html = f'<p class="reco">{esc(recommendation)}</p>' if recommendation else ""
        per_photo = all(f.scope is Scope.PHOTO for f in findings)
        items: list[str] = []
        if per_photo:
            for finding in findings[:MAX_FILES_LISTED]:
                name = ", ".join(finding.affected_files) if finding.affected_files else ""
                items.append(f"<li><code>{esc(name)}</code> \u2014 {esc(finding.message)}</li>")
            if len(findings) > MAX_FILES_LISTED:
                rem = len(findings) - MAX_FILES_LISTED
                items.append(
                    f'<li class="muted">… et {_plural(rem, "autre photographie", "autres photographies")}</li>'
                )
        else:
            for finding in findings[:MAX_FILES_LISTED]:
                files = list(finding.affected_files)
                listed = ", ".join(f"<code>{esc(n)}</code>" for n in files[:8])
                extra = f" (+{len(files) - 8})" if len(files) > 8 else ""
                items.append(f"<li>{esc(finding.message)}<br><span class=\"muted\">{listed}{extra}</span></li>")
            if len(findings) > MAX_FILES_LISTED:
                rem = len(findings) - MAX_FILES_LISTED
                items.append(
                    f'<li class="muted">… et {_plural(rem, "autre constat", "autres constats")}</li>'
                )
        filter_btn = (
            f'<button type="button" class="linkbtn js-only" data-rule-btn="{esc(rule_id)}" aria-pressed="false">'
            "Voir ces photographies dans la table</button>"
            if photos
            else ""
        )
        blocks.append(
            f'<details class="rule {esc(level)}"><summary>{_pill(level)} <strong>{esc(rule_label(rule_id))}</strong> '
            f'<span class="count">{_plural(len(photos), "photo")}</span></summary>'
            f'<div class="rule-body">{reco_html}'
            f"{filter_btn}"
            f'<ul class="items">{"".join(items)}</ul></div></details>'
        )

    per_rule: dict[str, set[str]] = {}
    for finding in report.findings:
        if rule_category(finding.rule_id) is not RuleCategory.PROFILE and finding.affected_files:
            per_rule.setdefault(finding.rule_id, set()).update(finding.affected_files)
    frequent = sorted(per_rule, key=lambda r: (-len(per_rule[r]), r))[:4]
    frequent_html = ""
    if frequent:
        frequent_items = " \u00b7 ".join(
            f"{esc(rule_label(r))}\u00a0: {_plural(len(per_rule[r]), 'photo')}" for r in frequent
        )
        frequent_html = (
            f'<p class="muted">Signalements les plus fréquents\u00a0: '
            f"{frequent_items}.</p>"
        )
    return head + "".join(blocks) + levels_html + frequent_html + "</section>"


def _group_card(kind: str, groups: Sequence[ProfileGroup]) -> str:
    """Carte d'un critère : une barre cliquable par groupe.

    La barre porte le jeton du groupe (``data-key``) et une largeur
    proportionnelle à sa part, d'au moins 1 %. Au plus ``MAX_BAR_ROWS``
    lignes sont affichées, le groupe « Non renseigné » restant visible ;
    les autres sont résumés en « + N autres groupes ». Le sous-titre
    donne le nombre de groupes renseignés.
    """
    known = sum(1 for g in groups if g.key is not None)
    subtitle = _plural(known, "groupe") if known else "aucune donnée"
    shown, hidden = list(groups[:MAX_BAR_ROWS]), list(groups[MAX_BAR_ROWS:])
    none_idx = next((i for i, g in enumerate(groups) if g.key is None), None)
    if hidden and none_idx is not None and none_idx >= MAX_BAR_ROWS:
        shown = list(groups[: MAX_BAR_ROWS - 1]) + [groups[none_idx]]
        hidden = [
            g for i, g in enumerate(groups[MAX_BAR_ROWS - 1 :], start=MAX_BAR_ROWS - 1) if i != none_idx
        ]
    rows = []
    for group in shown:
        token = group_token(group.key)
        percent = max(1.0, group.share * 100) if group.count else 0.0
        rows.append(
            f'<li><button type="button" class="bar{" unspecified" if group.key is None else ""}" '
            f'data-kind="{esc(kind)}" data-key="{esc(token)}" aria-pressed="false" '
            f'style="--p:{percent:.1f}%" title="Filtrer la table sur ce groupe">'
            f'<span class="lab">{esc(group.label)}</span>'
            f'<span class="num">{group.count} \u00b7 {fr_percent(group.share)}</span></button></li>'
        )
    more = f'<li class="muted more">+ {_plural(len(hidden), "autre groupe", "autres groupes")}</li>' if hidden else ""
    return (
        f'<div class="card"><h3>{esc(KIND_TITLES[kind])} <small>{esc(subtitle)}</small></h3>'
        f'<ul class="bars">{"".join(rows)}{more}</ul></div>'
    )


def _section_profile(report: DatasetReport, groups: Mapping[str, Sequence[ProfileGroup]]) -> str:
    """Section « Profil du dataset ».

    Points d'attention (constats de profil assortis d'une
    recommandation, du plus grave au moins grave), une carte par
    critère présent dans ``groups`` (dans l'ordre de ``ALL_KINDS``),
    puis la régularité d'acquisition si elle n'est pas déjà parmi les
    points d'attention.
    """
    default_rank = len(SEVERITY_ORDER)
    profile = [f for f in report.findings if rule_category(f.rule_id) is RuleCategory.PROFILE]
    notable = sorted(
        (f for f in profile if f.recommendation),
        key=lambda f: SEVERITY_RANK.get(f.severity.value, default_rank),
    )
    if notable:
        items = "".join(
            f'<li>{_pill(f.severity.value)}<div><span>{esc(f.message)}</span>'
            f'<span class="reco">{esc(f.recommendation)}</span></div></li>'
            for f in notable
        )
        attention = f'<div class="card wide"><h3>Points d\u2019attention du dataset</h3><ul class="notes">{items}</ul></div>'
    else:
        attention = (
            '<div class="card wide"><h3>Points d\u2019attention du dataset</h3>'
            '<p class="empty">Aucun point d\u2019attention : le dataset est homogène sur ces critères.</p></div>'
        )

    cards = "".join(_group_card(kind, groups[kind]) for kind in ALL_KINDS if kind in groups)

    # La plage de dates est dans la synthèse narrative et la
    # chronologie, les fichiers ignorés dans la synthèse : ne reste ici
    # que la régularité d'acquisition, si elle n'est pas déjà parmi les
    # points d'attention (constats comparés par identité).
    shown = {id(f) for f in notable}
    lines = [f.message for f in profile if f.rule_id == "time_regularity" and id(f) not in shown]
    acquisition = ""
    if lines:
        acquisition = (
            '<div class="card wide"><h3>Régularité d\u2019acquisition</h3>'
            f'<ul class="plain">{"".join(f"<li>{esc(text)}</li>" for text in lines)}</ul></div>'
        )
    return (
        '<section id="profil"><h2>Profil du dataset</h2>'
        '<p class="muted">Ces constats décrivent le dataset entier ; ils ne sont pas recopiés sur chaque '
        'photographie. Cliquez sur un groupe pour filtrer la table des photographies.</p>'
        f'{attention}<div class="cards">{cards}</div>{acquisition}</section>'
    )


def _section_timeline(report: DatasetReport, level_by_path: Mapping[str, str]) -> str:
    """Section « Chronologie » : un graphique SVG par cohorte.

    Seules les cohortes d'au moins deux photographies sont tracées ;
    chaîne vide s'il n'y en a aucune (ou si leur calcul échoue). Jusqu'à
    ``TIMELINE_TICK_LIMIT`` photographies, une barre par photo, plus
    haute et colorée selon son niveau si elle est à signaler (un
    ``<title>`` pour les 300 premières seulement) ; au-delà, un
    histogramme de ``TIMELINE_BINS`` colonnes, colorées selon le pire
    niveau de leurs photos. ``level_by_path`` donne le niveau de chaque
    chemin. Le nombre de photographies sans date exploitable et celui
    des cohortes à une seule photographie sont indiqués sous les graphiques.
    """
    try:
        from core.analysis_engine import build_cohorts

        all_cohorts = build_cohorts(report.photos)
    except Exception:  # noqa: BLE001 — la chronologie est un complément : jamais bloquante
        LOGGER.warning("Impossible de construire la chronologie du rapport HTML", exc_info=True)
        return ""
    cohorts = [c for c in all_cohorts if c.count >= 2]
    if not cohorts:
        return ""
    isolated = sum(c.count for c in all_cohorts if c.count < 2)
    # Dessin SVG : largeur, marge latérale et hauteur du ``viewBox``.
    width, pad, height = 1000, 14, 66
    blocks: list[str] = []
    for cohort in cohorts:
        first, last = cohort.entries[0], cohort.entries[-1]
        span = (last.refined - first.refined).total_seconds()

        def x_of(entry, span=span, first=first) -> float:
            """Abscisse proportionnelle à l'instant affiné.

            Au centre si la durée de la cohorte est nulle.
            """
            fraction = (entry.refined - first.refined).total_seconds() / span if span else 0.5
            return pad + fraction * (width - 2 * pad)

        marks: list[str] = []
        if cohort.count <= TIMELINE_TICK_LIMIT:
            titled = 0
            for entry in cohort.entries:
                level = level_by_path.get(entry.relative_path, NONE_LEVEL)
                top = 22 if level == NONE_LEVEL else 8
                x = x_of(entry)
                title = ""
                if level != NONE_LEVEL and titled < 300:
                    titled += 1
                    title = f"<title>{esc(entry.relative_path)} \u2014 {esc(_fmt_datetime(entry.datetime_original))}</title>"
                marks.append(f'<line class="t {esc(level)}" x1="{x:.1f}" x2="{x:.1f}" y1="{top}" y2="44">{title}</line>')
        else:
            bins: list[list[str]] = [[] for _ in range(TIMELINE_BINS)]
            for entry in cohort.entries:
                index = min(
                    TIMELINE_BINS - 1,
                    max(0, int((x_of(entry) - pad) / (width - 2 * pad) * TIMELINE_BINS)),
                )
                bins[index].append(level_by_path.get(entry.relative_path, NONE_LEVEL))
            peak = max(len(b) for b in bins)
            bar_width = (width - 2 * pad) / TIMELINE_BINS
            for i, members in enumerate(bins):
                if not members:
                    continue
                worst = min(members, key=lambda c: SEVERITY_RANK.get(c, len(SEVERITY_ORDER)))
                bar_height = 4 + 34 * len(members) / peak
                marks.append(
                    f'<rect class="t {esc(worst)}" x="{pad + i * bar_width:.1f}" y="{44 - bar_height:.1f}" '
                    f'width="{max(bar_width - 0.4, 0.6):.1f}" height="{bar_height:.1f}"></rect>'
                )
        svg = (
            f'<svg viewBox="0 0 {width} {height}" role="img" preserveAspectRatio="none" '
            f'aria-label="Chronologie de {cohort.count} photographies">'
            f'{"".join(marks)}<line class="axis" x1="{pad}" x2="{width - pad}" y1="44" y2="44"></line>'
            f'<text x="{pad}" y="60">{esc(_fmt_datetime(first.datetime_original))}</text>'
            f'<text x="{width - pad}" y="60" text-anchor="end">{esc(_fmt_datetime(last.datetime_original))}</text></svg>'
        )
        blocks.append(
            f'<div class="card wide"><h3>{_plural(cohort.count, "photographie")} '
            f"<small>{esc(cohort.base_label)} \u2014 durée {esc(fr_duration(span))}</small></h3>{svg}</div>"
        )
    undated = sum(1 for p in report.photos if p.datetime_original is None)
    notes: list[str] = []
    if undated:
        notes.append(f'<p class="muted">{_plural(undated, "photographie")} sans date exploitable.</p>')
    if isolated:
        notes.append(
            f'<p class="muted">{_plural(isolated, "photographie datée isolée", "photographies datées isolées")} '
            "dans une cohorte distincte (non tracée).</p>"
        )
    has_histogram = any(cohort.count > TIMELINE_TICK_LIMIT for cohort in cohorts)
    has_bars = any(cohort.count <= TIMELINE_TICK_LIMIT for cohort in cohorts)
    if has_histogram and has_bars:
        legend = (
            "Barres individuelles pour les cohortes de petite taille ; histogramme par colonnes "
            "pour les grandes cohortes (couleur selon le niveau le plus grave, sans survol individuel)."
        )
    elif has_histogram:
        legend = (
            "Histogramme : chaque colonne regroupe plusieurs photographies ; la couleur indique "
            "le niveau le plus grave. Aucun survol individuel n'est disponible."
        )
    else:
        legend = (
            "Une barre par photographie ; les photographies à signaler sont plus hautes et colorées "
            "selon leur niveau. Survolez-les pour les identifier."
        )
    return (
        '<section id="chronologie"><h2>Chronologie</h2>'
        f'<p class="muted">{legend}</p>'
        f'{"".join(blocks)}{"".join(notes)}</section>'
    )


# --- table des photographies -----------------------------------------

# Colonnes : (titre, type de tri ``text`` ou ``num``). Celles qui
# servent à décider (Niveau, Signalements, Statut) viennent juste après
# le nom du fichier : elles restent visibles sans défilement
# horizontal. La colonne « Coordonnées » (si ``include_gps``) s'insère
# après ``_COLUMNS`` et avant ``_COLUMNS_TAIL``.
_COLUMNS_LEAD: tuple[tuple[str, str], ...] = (
    ("Fichier", "text"), ("Niveau", "num"), ("Signalements", "text"), ("Statut", "text"),
)
_COLUMNS: tuple[tuple[str, str], ...] = (
    ("Date et heure", "num"), ("Format", "text"), ("Dimensions", "num"),
    ("Orientation", "text"), ("Appareil", "text"), ("Focale", "num"), ("Ouv.", "num"), ("ISO", "num"),
    ("Vitesse", "num"), ("Flash", "text"), ("GPS", "text"),
)
_COLUMNS_TAIL: tuple[tuple[str, str], ...] = (("Lecture", "text"),)


def _select(name: str, label: str, options: Sequence[tuple[str, str]], placeholder: str = "Tous") -> str:
    """Liste de filtre ; ``options`` : couples (valeur, texte).

    ``name`` devient ``data-filter`` (lu par le JavaScript), ``label``
    le texte et ``data-label`` ; ``placeholder`` est l'option vide.
    """
    opts = "".join(f'<option value="{esc(v)}">{esc(t)}</option>' for v, t in options)
    return (
        f'<label>{esc(label)}<select data-filter="{esc(name)}" data-label="{esc(label)}">'
        f'<option value="">{esc(placeholder)}</option>{opts}</select></label>'
    )


def _toolbar(
    rows: Sequence[PhotoRow],
    groups: Mapping[str, Sequence[ProfileGroup]],
    rule_levels: Mapping[str, str] | None = None,
) -> str:
    """Barre de filtres de la table (éléments ``js-only``).

    Recherche de fichier, niveau, signalement et statut, puis « Plus de
    filtres » avec un sélecteur par critère de ``groups``. Chaque option
    porte son effectif calculé sur toutes les lignes (``rows``), pas
    seulement sur celles affichées. ``rule_levels`` est conservé pour
    compatibilité d'appel.
    """
    del rule_levels
    level_counts = Counter(r.level for r in rows)
    levels = [
        (code, f"{LEVEL_NONE_LABEL if code == NONE_LEVEL else SEVERITY_LABELS[code]} ({level_counts[code]})")
        for code in (*SEVERITY_ORDER, NONE_LEVEL) if level_counts.get(code)
    ]
    rule_counts = Counter(rule for r in rows for rule in r.rules)
    rules = [(rid, f"{rule_label(rid)} ({rule_counts[rid]})") for rid in ordered_rule_ids(rule_counts)]
    status_counts = Counter(_status_group(r.status_code) for r in rows)
    ordered_groups = [group for group in _STATUS_GROUP_ORDER if status_counts.get(group)]
    ordered_groups.extend(
        sorted(group for group in status_counts if group not in _STATUS_GROUP_ORDER)
    )
    statuses = [
        (group, f"{_status_group_label(group)} ({status_counts[group]})")
        for group in ordered_groups
    ]
    primary = (
        _select("level", "Niveau", levels, "Tous")
        + _select("rule", "Signalement", rules, "Tous")
        + _select("status", "Statut", statuses, "Tous")
    )
    advanced = "".join(
        _select(kind, FILTER_LABELS[kind],
                [(group_token(g.key), f"{g.label} ({g.count})") for g in groups.get(kind, ())])
        for kind in ALL_KINDS if kind in groups
    )
    return (
        '<div class="toolbar js-only">'
        '<input id="f-search" type="search" placeholder="Rechercher un fichier…" aria-label="Rechercher un fichier">'
        f"{primary}"
        '<button type="button" id="f-reset" class="linkbtn">Réinitialiser</button>'
        '<span id="count" role="status"></span>'
        f'<details class="more"><summary>Plus de filtres</summary><div class="toolbar-grid">{advanced}</div></details>'
        '</div><div id="active-filters" class="chips js-only" aria-live="polite"></div>'
    )


def _row_html(row: PhotoRow, include_gps: bool) -> str:
    """Ligne ``<tr>`` d'une photographie.

    Les attributs ``data-*`` (nom en minuscules, niveau, règles, statut
    et un jeton par critère) servent aux filtres JavaScript ; ``data-v``
    donne la valeur de tri des colonnes numériques ou complexes. Les
    cellules suivent l'ordre des colonnes de ``_section_photos``. La
    cellule de coordonnées n'existe que si ``include_gps`` ; elle est
    vide si la photo n'a pas de position exploitable.
    """
    photo = row.photo
    width = photo.width_effective
    height = photo.height_effective
    if width and height:
        dims = f"{width}\u00d7{height}"
        pixels = width * height
    else:
        dims = ""
        pixels = 0
    orientation = ORIENTATION_LABELS.get(photo.orientation.value if photo.orientation else "", "")
    lecture = photo.read_result.value
    lecture_cell = f'<span class="muted">{esc(lecture)}</span>' if photo.read_result is ReadResult.OK else esc(lecture)
    level_label = "\u2014" if row.level == NONE_LEVEL else SEVERITY_LABELS.get(row.level, row.level)
    tags = "".join(
        f'<span class="tag" title="{esc(rule)}">{esc(rule_label(rule))}</span>' for rule in row.rules
    )
    tags_sort = " ".join(rule_label(rule) for rule in row.rules).lower()
    if row.findings:
        detail = "".join(
            f'<div class="f">{_pill(f.severity.value)} {esc(f.message)}'
            + (f'<span class="reco">{esc(f.recommendation)}</span>' if f.recommendation else "")
            + "</div>"
            for f in row.findings
        )
        name_cell = f'<details class="rowd"><summary>{esc(photo.relative_path)}</summary>{detail}</details>'
    else:
        name_cell = esc(photo.relative_path)

    def num_attr(value: float | int | None) -> str:
        """Valeur de tri numérique : texte échappé, vide si nulle ou non finie."""
        if value is None or isinstance(value, bool):
            return ""
        if isinstance(value, float) and not math.isfinite(value):
            return ""
        return esc(value) if value else ""

    focal_text = fr_number(photo.focal_length_mm, 1) if _is_positive_finite(photo.focal_length_mm) else ""
    aperture_text = fr_number(photo.aperture_f, 1) if _is_positive_finite(photo.aperture_f) else ""
    iso_value = photo.iso if isinstance(photo.iso, int) and not isinstance(photo.iso, bool) and photo.iso > 0 else ""
    shutter_text = fr_shutter(photo.exposure_time_s) if _is_positive_finite(photo.exposure_time_s) else ""
    flash_text = (
        "" if photo.flash_fired is None else ("Oui" if photo.flash_fired else "Non")
    )

    gps_cell = ""
    if include_gps:
        if (
            photo.has_gps
            and photo.gps is not None
            and math.isfinite(photo.gps.latitude)
            and math.isfinite(photo.gps.longitude)
        ):
            gps_cell = f"<td>{esc(f'{photo.gps.latitude:.6f}, {photo.gps.longitude:.6f}')}</td>"
        else:
            gps_cell = "<td></td>"
    name_lower = photo.relative_path.lower()
    attrs = "".join(f' data-g-{esc(kind)}="{esc(row.tokens[kind])}"' for kind in ALL_KINDS)
    status_group = _status_group(row.status_code)
    status_label = _status_group_label(status_group)
    return (
        f'<tr class="lvl-{esc(row.level)}" data-name="{esc(name_lower)}" '
        f'data-level="{esc(row.level)}" data-rules=" {esc(" ".join(row.rules))} " '
        f'data-status="{esc(status_group)}"{attrs}>'
        f'<td data-v="{esc(name_lower)}">{name_cell}</td>'
        f'<td data-v="{row.level_rank}">{esc(level_label)}</td>'
        f'<td data-v="{esc(tags_sort)}">{tags}</td>'
        f"<td>{esc(status_label)}</td>"
        f'<td data-v="{_datetime_sort_value(photo.datetime_original)}">{esc(_fmt_datetime(photo.datetime_original))}</td>'
        f"<td>{esc(photo.format or '')}</td>"
        f'<td data-v="{pixels or ""}">{esc(dims)}</td>'
        f"<td>{esc(orientation)}</td>"
        f"<td>{esc(photo.camera_label or '')}</td>"
        f'<td data-v="{num_attr(photo.focal_length_mm if focal_text else None)}">{esc(focal_text)}</td>'
        f'<td data-v="{num_attr(photo.aperture_f if aperture_text else None)}">{esc(aperture_text)}</td>'
        f'<td data-v="{esc(iso_value)}">{esc(iso_value)}</td>'
        f'<td data-v="{num_attr(photo.exposure_time_s if shutter_text else None)}">{esc(shutter_text)}</td>'
        f"<td>{esc(flash_text)}</td>"
        f'<td>{"Oui" if photo.has_gps else "Non"}</td>{gps_cell}'
        f"<td>{lecture_cell}</td></tr>"
    )


def _section_photos(
    all_rows: Sequence[PhotoRow],
    shown: Sequence[PhotoRow],
    groups: Mapping[str, Sequence[ProfileGroup]],
    rule_levels: Mapping[str, str],
    include_gps: bool,
) -> str:
    """Section « Photographies » : bandeau éventuel, filtres et table.

    ``shown`` contient les lignes écrites et ``all_rows`` toutes celles
    du rapport : si ``shown`` est plus courte, un bandeau signale la
    troncature et le titre indique « N sur TOTAL ». La barre de filtres
    et ``data-total`` portent sur ``all_rows``. Une colonne
    « Coordonnées » est ajoutée si ``include_gps``.
    """
    total, count = len(all_rows), len(shown)
    banner = ""
    if count < total:
        banner = (
            '<div class="banner"><strong>Attention\u00a0:</strong> la table de ce rapport est tronquée à '
            f"{count} lignes sur {total} (les plus importantes d\u2019abord, par niveau décroissant). "
            f"Les effectifs, le profil et la répartition par niveau portent sur les {total} photographies\u00a0; "
            "les filtres de la table ne portent que sur les lignes affichées. "
            "Utilisez l\u2019export JSON ou CSV pour la liste complète.</div>"
        )
    head_cells = (
        list(_COLUMNS_LEAD) + list(_COLUMNS)
        + ([("Coordonnées", "text")] if include_gps else []) + list(_COLUMNS_TAIL)
    )
    head = "".join(f'<th scope="col" data-sort="{kind}"><button type="button">{esc(name)}</button></th>' for name, kind in head_cells)
    body = "".join(_row_html(row, include_gps) for row in shown)
    heading = f"Photographies ({count} sur {total})" if count < total else f"Photographies ({total})"
    return (
        f'<section id="photos"><h2>{heading}</h2>{banner}'
        f"{_toolbar(all_rows, groups, rule_levels)}"
        f'<div class="tablewrap"><table id="photos-table" data-total="{total}"><thead><tr>'
        f"{head}</tr></thead><tbody>{body}</tbody></table></div></section>"
    )


# ---------------------------------------------------------------------------
# CSS et JavaScript (en ligne : aucune ressource externe).
# ---------------------------------------------------------------------------

# Feuille de style en ligne : thèmes clair et sombre
# (``prefers-color-scheme``) et mise en page d'impression.
_CSS = """
:root{--bg:#f5f6f8;--card:#fff;--text:#1c2733;--muted:#667085;--border:#d9dde4;--accent:#2c5f8a;
--soft:#eef3f8;--bar:#cfe0f1;--pill-text:#fff;--information:#4a7ba6;--attention:#b58a1f;
--avertissement:#c2622a;--problematique:#a83232;--none:#8a93a6;--off-white:#e8e1d3;--banner:#fff4e0;--banner-b:#e8b464;
--t-problematique:rgba(168,50,50,.10);--t-avertissement:rgba(194,98,42,.10);--t-attention:rgba(181,138,31,.06)}
@media (prefers-color-scheme:dark){:root{--bg:#14161b;--card:#1b1e25;--text:#e8eaf0;--muted:#9aa3b2;
--border:#2a2e38;--accent:#7db3e6;--soft:#202733;--bar:#24406e;--pill-text:#111;--information:#38bdf8;
--attention:#fbbf24;--avertissement:#f59e0b;--problematique:#ef4444;--none:#667085;--off-white:#f2ede4;
--banner:#33290f;--banner-b:#8a6a1f;
--t-problematique:rgba(239,68,68,.14);--t-avertissement:rgba(245,158,11,.12);--t-attention:rgba(251,191,36,.07)}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 "Segoe UI","Noto Sans",Arial,sans-serif}
code{font-family:Consolas,"Liberation Mono",monospace;font-size:12.5px}
header.top{background:var(--accent);color:#fff;padding:18px 28px}
header.top h1{margin:0 0 6px;font-size:21px}header.top p{margin:2px 0;font-size:13px;opacity:.93}
@media (prefers-color-scheme:dark){header.top{background:#1f3550}}
nav.nav{position:sticky;top:0;z-index:20;display:flex;gap:4px;flex-wrap:wrap;padding:6px 20px;background:var(--card);
border-bottom:1px solid var(--border)}
nav.nav a{color:var(--text);text-decoration:none;padding:5px 12px;border-radius:6px;font-weight:600;font-size:13px}
nav.nav a:hover,nav.nav a:focus{background:var(--soft);outline:none}
main{padding:20px 28px;max-width:1500px;margin:0 auto}
section{margin-bottom:26px;scroll-margin-top:52px}
h2{font-size:18px;margin:0 0 10px;color:var(--accent)}h3{font-size:14px;margin:14px 0 6px}
h3 small{font-weight:400;color:var(--muted);margin-left:6px}
.muted{color:var(--muted)}.empty{color:var(--muted);font-style:italic}
.narrative p{margin:6px 0}
.equipment{margin:0 0 4px}
.equip-title{margin:6px 0 2px}
.equip-summary{margin:2px 0 8px}
.equip-group{font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);margin:2px 0 6px;
text-align:center}
.levelbar.expo-bar{height:5px;border-radius:3px;background:var(--none);margin:6px 0 8px}
.expo-cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:8px;margin:8px 0}
.expo-card{background:var(--card);border:1px solid var(--border);border-left:4px solid var(--off-white);border-radius:8px;
padding:6px 12px 8px}
.expo-head{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap}
.expo-label{color:var(--text);font-weight:700}
.expo-count,.expo-share{color:var(--muted)}.expo-count{font-size:13px;font-weight:600}
.expo-share{font-size:12px}.expo-value{color:var(--text);font-size:17px;font-weight:700;margin-top:2px}
.facts{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:4px 16px;margin:0 0 8px;padding:0}
.fact{display:contents}
.fact dt{font-weight:600;white-space:nowrap}
.fact dd{margin:0}
.fact-cov{color:var(--muted);font-weight:400;font-size:12px;margin-left:4px;white-space:nowrap}
@media (max-width:640px){.facts{grid-template-columns:1fr;gap:1px}.fact dt{white-space:normal}.fact dd{margin:0 0 6px}}
.cards.summary-cards{grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin:14px 0}
.card.stat{padding:8px 14px 12px}
.card.stat h3{margin:4px 0 6px;font-size:15px}
.stat-main{font-size:17px;font-weight:600;line-height:1.35;margin:2px 0}
.stat-main .linkbtn{font-size:12.5px;font-weight:600;padding:2px 8px;margin:1px 0}
.stat-sub{font-size:13px;font-weight:400}
.stat-muted{color:var(--muted)}.stat-warn{color:var(--avertissement)}.stat-bad{color:var(--problematique)}
.stat-details{margin:8px 0 0;padding-top:8px;border-top:1px solid var(--border);font-size:12.5px;color:var(--muted)}
.stat-details>summary{display:flex;align-items:center;gap:6px;width:max-content;cursor:pointer;list-style:none;
color:var(--muted);font-size:12px;user-select:none}
.stat-details>summary::-webkit-details-marker{display:none}
.stat-details>summary::before{content:"";display:inline-block;width:0;height:0;border-left:5px solid currentColor;
border-top:4px solid transparent;border-bottom:4px solid transparent;transition:transform .15s}
.stat-details[open]>summary::before{transform:rotate(90deg)}
.stat-details>summary:hover{color:var(--text)}
.stat-list{list-style:none;margin:6px 0 0;padding:0}
.stat-list li{margin:3px 0}.stat-details a{color:var(--accent)}
.stat-narrative{color:var(--text);margin:0 0 6px}.stat-narrative p{margin:4px 0}
.stat-note{display:block;font-size:11.5px;margin:1px 0 2px}
.stat-ignored{margin:4px 0 0;color:var(--muted);line-height:1.6;word-break:break-word}
.stat-ignored code{color:var(--text)}
.stat-unreadable{margin:4px 0 0;color:var(--muted);line-height:1.6;word-break:break-word}
.stat-unreadable code{display:block;color:var(--text)}
.stat-unreadable-scroll{max-height:220px;overflow-y:auto;padding-right:4px}
.stat-unreadable-btn{margin:4px 0}
.stat-k{display:block;color:var(--text);font-weight:600;margin:4px 0 2px}
.stat-link{display:flex;justify-content:space-between;gap:10px;width:100%;border:0;border-radius:4px;padding:2px 4px;
margin:0;background:none;color:inherit;font:inherit;text-align:left;cursor:default}
.stat-link .lab{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.stat-link .num{color:var(--muted);white-space:nowrap}
.sev.information{color:var(--information)}.sev.attention{color:var(--attention)}
.sev.avertissement{color:var(--avertissement)}.sev.problematique{color:var(--problematique)}
.sev.zero{color:var(--muted)}
.levelbar{display:flex;height:10px;border-radius:5px;overflow:hidden;background:var(--border);margin:6px 0}
.seg{display:block;min-width:2px}
.seg.information{background:var(--information)}.seg.attention{background:var(--attention)}
.seg.avertissement{background:var(--avertissement)}.seg.problematique{background:var(--problematique)}.seg.none{background:var(--none)}
.levels{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0}
.lvl{display:flex;align-items:baseline;gap:8px;background:var(--card);border:1px solid var(--border);border-radius:8px;
padding:6px 12px;color:inherit;font:inherit;cursor:default}
.lvl .n{font-size:17px;font-weight:700}.lvl .t{color:var(--muted)}.lvl .p{color:var(--muted);font-size:12px}
.lvl.problematique{border-left:4px solid var(--problematique)}.lvl.avertissement{border-left:4px solid var(--avertissement)}
.lvl.attention{border-left:4px solid var(--attention)}.lvl.information{border-left:4px solid var(--information)}
.lvl.none{border-left:4px solid var(--none)}
.js .lvl,.js .bar,.js .linkbtn,.js .stat-link{cursor:pointer}
.js .lvl:hover,.js .bar:hover,.js .stat-link:hover{background-color:var(--soft)}
[aria-pressed=true]{outline:2px solid var(--accent);outline-offset:1px}
.pill{display:inline-block;border-radius:999px;padding:0 9px;font-size:11.5px;font-weight:600;color:var(--pill-text);
background:var(--none);white-space:nowrap}
.pill.information{background:var(--information)}.pill.attention{background:var(--attention)}
.pill.avertissement{background:var(--avertissement)}.pill.problematique{background:var(--problematique)}
details.rule{background:var(--card);border:1px solid var(--border);border-left:4px solid var(--none);border-radius:8px;margin:8px 0}
details.rule.problematique{border-left-color:var(--problematique)}details.rule.avertissement{border-left-color:var(--avertissement)}
details.rule.attention{border-left-color:var(--attention)}details.rule.information{border-left-color:var(--information)}
details.rule>summary{cursor:pointer;padding:9px 14px;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.count{color:var(--muted);font-size:12.5px;margin-left:auto}
.rule-body{padding:0 16px 12px}.reco{display:block;color:var(--muted);font-style:italic;margin:2px 0 6px}
.items{margin:8px 0 0;padding-left:20px}.items li{margin:3px 0}
.linkbtn{background:none;border:1px solid var(--border);border-radius:6px;padding:3px 10px;color:var(--accent);font:inherit;
font-size:12.5px;cursor:default}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:14px}
.card{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:6px 14px 12px}
.card.wide{grid-column:1/-1;margin:14px 0}
.bars,.notes,.plain{list-style:none;margin:6px 0 0;padding:0}
.bar{display:flex;justify-content:space-between;gap:10px;width:100%;border:0;border-radius:4px;padding:4px 8px;margin:1px 0;
color:inherit;font:inherit;text-align:left;cursor:default;
background:linear-gradient(90deg,var(--bar) var(--p),transparent var(--p))}
.bar .lab{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.bar .num{color:var(--muted);white-space:nowrap}
.bar.unspecified .lab{color:var(--muted);font-style:italic}.more{padding:3px 8px}
.notes li{display:flex;gap:10px;margin:7px 0;align-items:flex-start}.notes li>div{display:flex;flex-direction:column}
.plain li{margin:4px 0}
svg{width:100%;height:auto;display:block}svg .t{stroke:var(--none);stroke-width:1.4;fill:var(--none);opacity:.55}
svg line.t.information,svg rect.t.information{stroke:var(--information);fill:var(--information);opacity:1}
svg line.t.attention,svg rect.t.attention{stroke:var(--attention);fill:var(--attention);opacity:1}
svg line.t.avertissement,svg rect.t.avertissement{stroke:var(--avertissement);fill:var(--avertissement);opacity:1}
svg line.t.problematique,svg rect.t.problematique{stroke:var(--problematique);fill:var(--problematique);opacity:1}
svg .axis{stroke:var(--border);stroke-width:1.5}svg text{fill:var(--muted);font-size:11px}
.banner{background:var(--banner);border:1px solid var(--banner-b);border-radius:6px;padding:10px 14px;margin:10px 0}
.toolbar{flex-wrap:wrap;gap:10px;align-items:flex-end;margin:10px 0}
.toolbar label{display:flex;flex-direction:column;font-size:12px;color:var(--muted);gap:2px}
.toolbar select,.toolbar input{padding:4px 7px;border:1px solid var(--border);border-radius:5px;background:var(--card);
color:var(--text);font:inherit;max-width:240px}
.toolbar details.more{flex-basis:100%}.toolbar details.more summary{cursor:pointer;color:var(--accent);font-size:13px}
.toolbar-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:10px;margin-top:8px}
#count{color:var(--muted);font-size:13px;margin-left:auto}
.chips{flex-wrap:wrap;gap:6px;margin-bottom:8px}
.chip{background:var(--soft);border:1px solid var(--accent);border-radius:999px;padding:2px 11px;color:var(--text);
font:inherit;font-size:12.5px;cursor:pointer}
.js-only{display:none}.js .js-only{display:revert}.js .toolbar.js-only{display:flex}.js .chips.js-only{display:flex}
.tablewrap{overflow:auto;max-height:78vh;border:1px solid var(--border);border-radius:8px;background:var(--card)}
table{border-collapse:collapse;width:100%;font-size:12.5px}
th,td{border-bottom:1px solid var(--border);padding:4px 8px;text-align:left;vertical-align:top;white-space:nowrap}
td:first-child,td:nth-child(3){white-space:normal}td:first-child{min-width:190px}td:nth-child(3){min-width:200px}
th{position:sticky;top:0;background:var(--soft);z-index:2;padding:0}
th button{all:unset;display:block;padding:6px 8px;font-weight:600;width:100%;box-sizing:border-box}
.js th button{cursor:pointer}th[aria-sort=ascending] button::after{content:" \u25b2"}th[aria-sort=descending] button::after{content:" \u25bc"}
tr[hidden]{display:none}
tr.lvl-problematique td{background:var(--t-problematique)}tr.lvl-avertissement td{background:var(--t-avertissement)}
tr.lvl-attention td{background:var(--t-attention)}
.tag{display:inline-block;border:1px solid var(--border);border-radius:4px;padding:0 6px;margin:1px 3px 1px 0;font-size:11.5px;
background:var(--card)}
details.rowd summary{cursor:pointer}details.rowd .f{margin:5px 0 3px 12px;white-space:normal;max-width:70ch}
details.inline summary{cursor:pointer;color:var(--accent)}
.report-note{background:var(--card);border:1px solid var(--border);border-left:4px solid var(--accent);
border-radius:6px;padding:10px 14px;margin:16px 0 0;color:var(--text)}
footer{color:var(--muted);font-size:12px;padding:6px 28px 24px;max-width:1500px;margin:0 auto}
@media print{
:root{--bg:#fff;--card:#fff;--text:#1c2733;--muted:#667085;--border:#d9dde4;--accent:#2c5f8a;
--soft:#eef3f8;--bar:#cfe0f1;--pill-text:#fff;--information:#4a7ba6;--attention:#b58a1f;
--avertissement:#c2622a;--problematique:#a83232;--none:#8a93a6;--off-white:#e8e1d3;--banner:#fff4e0;--banner-b:#e8b464}
body{background:#fff;color:#1c2733}
nav.nav,.js-only,.toolbar,.chips{display:none!important}header.top{background:none;color:#000}
.tablewrap{max-height:none;overflow:visible}.stat-unreadable-scroll{max-height:none;overflow:visible}details.rule .rule-body{display:block}}
"""

# Script en ligne : filtres, tri des colonnes et raccourcis, appliqués
# aux seules lignes présentes dans le HTML ; n'utilise jamais
# ``innerHTML``.
_JS = """
(function () {
  "use strict";
  var doc = document;
  doc.documentElement.className += " js";
  if (typeof window !== "undefined" && window.addEventListener) {
    window.addEventListener("beforeprint", function () {
      Array.prototype.forEach.call(doc.querySelectorAll("details"), function (d) {
        if (!d.open) { d.open = true; d.setAttribute("data-print-open", "1"); }
      });
    });
    window.addEventListener("afterprint", function () {
      Array.prototype.forEach.call(doc.querySelectorAll("details[data-print-open]"), function (d) {
        d.open = false;
        d.removeAttribute("data-print-open");
      });
    });
  }
  var table = doc.getElementById("photos-table");
  if (!table) { return; }
  var tbody = table.tBodies[0];
  var rows = Array.prototype.slice.call(tbody.rows);
  rows.forEach(function (row, i) { row.setAttribute("data-i", String(i)); });
  var selects = {};
  Array.prototype.forEach.call(doc.querySelectorAll("select[data-filter]"), function (s) {
    selects[s.getAttribute("data-filter")] = s;
  });
  var names = Object.keys(selects);
  var state = {};
  names.forEach(function (n) { state[n] = ""; });
  var search = "";
  var countEl = doc.getElementById("count");
  var total = parseInt(table.getAttribute("data-total") || String(rows.length), 10);
  var chipsEl = doc.getElementById("active-filters");
  var searchEl = doc.getElementById("f-search");
  var textCompare = (typeof Intl !== "undefined" && Intl.Collator)
    ? new Intl.Collator("fr", { sensitivity: "base" }).compare
    : function (a, b) { return a < b ? -1 : a > b ? 1 : 0; };

  function attrFor(name) {
    return name === "level" ? "data-level" : name === "status" ? "data-status" : "data-g-" + name;
  }
  function rowMatches(row) {
    if (search && row.getAttribute("data-name").indexOf(search) < 0) { return false; }
    for (var i = 0; i < names.length; i++) {
      var name = names[i], want = state[name];
      if (!want) { continue; }
      if (name === "rule") {
        if (row.getAttribute("data-rules").indexOf(" " + want + " ") < 0) { return false; }
      } else if (row.getAttribute(attrFor(name)) !== want) { return false; }
    }
    return true;
  }
  function pressed(selector, attr, name) {
    Array.prototype.forEach.call(doc.querySelectorAll(selector), function (el) {
      var key = attr ? el.getAttribute(attr) : el.getAttribute("data-key");
      var kind = name || el.getAttribute("data-kind");
      el.setAttribute("aria-pressed", state[kind] === key ? "true" : "false");
    });
  }
  function renderChips() {
    if (!chipsEl) { return; }
    while (chipsEl.firstChild) { chipsEl.removeChild(chipsEl.firstChild); }
    function addChip(text, clear) {
      var b = doc.createElement("button");
      b.type = "button"; b.className = "chip"; b.textContent = text + " \\u2715";
      b.title = "Retirer ce filtre"; b.addEventListener("click", clear);
      chipsEl.appendChild(b);
    }
    names.forEach(function (n) {
      if (!state[n]) { return; }
      var sel = selects[n], opt = sel.options[sel.selectedIndex];
      addChip(sel.getAttribute("data-label") + " : " + (opt ? opt.text : state[n]), function () { state[n] = ""; refresh(); });
    });
    if (search) { addChip("Nom : " + search, function () { search = ""; if (searchEl) { searchEl.value = ""; } refresh(); }); }
  }
  function refresh() {
    var shown = 0;
    rows.forEach(function (row) {
      var ok = rowMatches(row);
      row.hidden = !ok;
      if (ok) { shown++; }
    });
    if (countEl) {
      countEl.textContent = shown + " affichée" + (shown > 1 ? "s" : "") + " sur " + rows.length +
        (total > rows.length ? " (table tronquée : " + total + " photographies au total)" : "");
    }
    names.forEach(function (n) { if (selects[n].value !== state[n]) { selects[n].value = state[n]; } });
    pressed("[data-kind]", null, null);
    pressed("[data-rule-btn]", "data-rule-btn", "rule");
    renderChips();
  }
  function jump() {
    var target = doc.getElementById("photos");
    if (target && target.scrollIntoView) { target.scrollIntoView({ behavior: "smooth", block: "start" }); }
  }
  function toggle(name, value) {
    if (!(name in state)) { return; }
    state[name] = state[name] === value ? "" : value;
    refresh();
    if (state[name]) { jump(); }
  }

  names.forEach(function (n) {
    selects[n].addEventListener("change", function () { state[n] = selects[n].value; refresh(); });
  });
  if (searchEl) {
    searchEl.addEventListener("input", function () { search = searchEl.value.toLowerCase(); refresh(); });
  }
  var reset = doc.getElementById("f-reset");
  if (reset) {
    reset.addEventListener("click", function () {
      names.forEach(function (n) { state[n] = ""; });
      search = ""; if (searchEl) { searchEl.value = ""; }
      refresh();
    });
  }
  Array.prototype.forEach.call(doc.querySelectorAll("[data-kind]"), function (el) {
    el.addEventListener("click", function () { toggle(el.getAttribute("data-kind"), el.getAttribute("data-key")); });
  });
  Array.prototype.forEach.call(doc.querySelectorAll("[data-rule-btn]"), function (el) {
    el.addEventListener("click", function () { toggle("rule", el.getAttribute("data-rule-btn")); });
  });

  // --- tri des colonnes : croissant, décroissant, puis ordre d'origine -------------
  var sort = { col: -1, dir: 1 };
  var heads = Array.prototype.slice.call(table.tHead.rows[0].cells);
  function cellValue(row, col, numeric) {
    var td = row.cells[col], v = td.getAttribute("data-v");
    var raw = v !== null ? v : (col === 0 ? row.getAttribute("data-name") : td.textContent.trim().toLowerCase());
    if (!numeric) { return raw; }
    var n = parseFloat(String(raw).replace(",", "."));
    return isNaN(n) ? null : n;
  }
  function applySort() {
    var numeric = sort.col >= 0 && heads[sort.col].getAttribute("data-sort") === "num";
    var keyed = rows.map(function (row, idx) {
      return {
        row: row,
        idx: idx,
        orig: sort.col < 0 ? Number(row.getAttribute("data-i")) : 0,
        val: sort.col < 0 ? null : cellValue(row, sort.col, numeric)
      };
    });
    keyed.sort(function (a, b) {
      if (sort.col < 0) { return a.orig - b.orig; }
      var x = a.val, y = b.val;
      if (x === null || x === "") { return (y === null || y === "") ? a.idx - b.idx : 1; }
      if (y === null || y === "") { return -1; }
      var cmp = numeric ? (x < y ? -1 : x > y ? 1 : 0) : textCompare(x, y);
      return cmp ? cmp * sort.dir : a.idx - b.idx;
    });
    var frag = doc.createDocumentFragment();
    rows = keyed.map(function (item) {
      frag.appendChild(item.row);
      return item.row;
    });
    tbody.appendChild(frag);
    heads.forEach(function (th, i) {
      if (i === sort.col) { th.setAttribute("aria-sort", sort.dir === 1 ? "ascending" : "descending"); }
      else { th.removeAttribute("aria-sort"); }
    });
  }
  heads.forEach(function (th, i) {
    var btn = th.querySelector("button");
    if (!btn) { return; }
    btn.addEventListener("click", function () {
      if (sort.col === i) { sort = sort.dir === 1 ? { col: i, dir: -1 } : { col: -1, dir: 1 }; }
      else { sort = { col: i, dir: 1 }; }
      applySort();
    });
  });
  refresh();
})();
"""


# ---------------------------------------------------------------------------
# Assemblage.
# ---------------------------------------------------------------------------


def _resolve_focal_rounding(report: DatasetReport) -> float:
    """Extrait ``focal_group_rounding_mm`` en sécurité avec repli par défaut."""
    analysis_cfg = report.analysis_config.get("analysis") if isinstance(report.analysis_config, Mapping) else None
    raw = (analysis_cfg or {}).get("focal_group_rounding_mm", DEFAULT_FOCAL_ROUNDING_MM)
    if isinstance(raw, bool):
        return DEFAULT_FOCAL_ROUNDING_MM
    try:
        rounding = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_FOCAL_ROUNDING_MM
    if not math.isfinite(rounding) or rounding <= 0:
        return DEFAULT_FOCAL_ROUNDING_MM
    return rounding


def render_html_report(
    report: DatasetReport,
    statuses: Mapping[str, str],
    include_gps: bool,
    max_rows: int,
    narratives: Sequence[str],
    *,
    equipment_facts: EquipmentFacts | None = None,
    preparation_applied: bool = False,
) -> str:
    """Page HTML complète.

    ``narratives`` : paragraphes narratifs rendus sous les cartes du tableau
    de bord ; un paragraphe « Plage temporelle » est déplacé dans les détails
    repliés de la carte « Plage temporelle ».
    ``equipment_facts`` : fiche structurée équipement/exposition dont seul le
    bloc « Information d'exposition » est rendu sous ces paragraphes
    (facultative pour compatibilité ; fournie par
    ``report_generator.build_html_report``).
    ``include_gps`` ajoute les coordonnées à la table et l'indique en
    pied de page. ``max_rows`` plafonne la table (doit être ``>= 0``) :
    seules les premières lignes, par niveau décroissant, sont écrites.
    Les sections sont assemblées dans l'ordre tableau de bord, signalements
    des photographies, profil, chronologie (omise si vide) et photographies,
    avec CSS et JavaScript en ligne. Un bandeau signale une analyse partielle
    (``report.is_partial``). ``preparation_applied`` supprime la note de fin
    de rapport ; sinon, après le tableau, elle rappelle que le rapport est un
    instantané du tri sans déplacement de fichiers et recommande de le
    réexporter après l'étape « 3. Appliquer les rejets et renommer ».
    """
    if isinstance(max_rows, bool) or max_rows < 0:
        raise ValueError(f"max_rows doit être un entier >= 0 (reçu : {max_rows!r}).")

    rounding = _resolve_focal_rounding(report)
    all_rows, rule_levels = _build_rows_and_levels(report, statuses, rounding)
    shown = all_rows[:max_rows] if len(all_rows) > max_rows else all_rows
    groups: dict[str, tuple[ProfileGroup, ...]] = {
        **build_groups(report.photos, rounding),
        **build_extra_groups(report.photos),
    }
    level_by_path = {row.photo.relative_path: row.level for row in all_rows}

    partial = ""
    partial_banner = ""
    if report.is_partial:
        partial = " \u2014 <strong>analyse partielle (annulée)</strong>"
        partial_banner = (
            '<div class="banner"><strong>Analyse partielle\u00a0:</strong> l\u2019analyse a été annulée ; '
            "les signalements n\u2019ont pas été calculés et les données de lecture sont incomplètes.</div>"
        )
    title = esc(f"Rapport \u2014 {report.default_dataset_name}")
    gps_note = (
        "Les coordonnées GPS sont incluses dans ce rapport."
        if include_gps else "Les coordonnées GPS sont exclues de ce rapport."
    )
    timeline_html = _section_timeline(report, level_by_path)
    temporal_narratives, other_narratives = _split_temporal_narratives(narratives)
    dated_count = sum(
        1
        for photo in report.photos
        if isinstance(photo.datetime_original, datetime)
    )
    temporal_html = _render_temporal_narrative(
        temporal_narratives, dated_count=dated_count
    )
    summary_html = _render_summary_content(other_narratives, equipment_facts)
    sections = "".join((
        _section_dashboard(
            report,
            groups,
            equipment_facts,
            has_timeline=bool(timeline_html),
            temporal_html=temporal_html,
            summary_html=summary_html,
        ),
        _section_examine(report, rule_levels, all_rows),
        _section_profile(report, groups),
        timeline_html,
        _section_photos(all_rows, shown, groups, rule_levels, include_gps),
    ))
    nav_items = [
        ("tableau-de-bord", "Tableau de bord"),
        ("signalements-photographies", "Signalements des photographies"),
        ("profil", "Profil du dataset"),
    ]
    if timeline_html:
        nav_items.append(("chronologie", "Chronologie"))
    nav_items.append(("photos", "Photographies"))
    nav = "".join(f'<a href="#{anchor}">{esc(text)}</a>' for anchor, text in nav_items)
    export_note = ""
    if not preparation_applied:
        export_note = (
            '\n<p class="report-note">Ce rapport enregistre l’état du tri '
            "(conservées / rejetées) au moment de l’export, sans déplacer "
            "les photographies. Il est recommandé de le réexporter après l’étape "
            "« 3. Appliquer les rejets et renommer ».</p>"
        )
    main_content = f"{partial_banner}{sections}{export_note}"

    return (
        '<!DOCTYPE html>\n<html lang="fr">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="light dark">\n'
        f"<title>{title}</title>\n<style>{_CSS}</style>\n</head>\n<body>\n"
        "<header class=\"top\">\n<h1>Photogrammetry Dataset Analyser \u2014 rapport d\u2019analyse</h1>\n"
        f"<p>Dataset\u00a0: <strong>{esc(report.default_dataset_name)}</strong></p>\n"
        f"<p>Dossier source\u00a0: {esc(report.source_path)}</p>\n"
        f"<p>Généré le {esc(report.generated_at.strftime('%d/%m/%Y %H:%M'))} \u2014 version "
        f"{esc(report.app_version)}{partial}</p>\n</header>\n"
        f'<nav class="nav" aria-label="Sections du rapport">{nav}</nav>\n'
        f"<main>\n{main_content}\n</main>\n"
        "<footer>Rapport autonome généré par Photogrammetry Dataset Analyser. "
        f"{gps_note} Sans JavaScript, la page reste complète et lisible\u00a0; le JavaScript ajoute "
        "les filtres, le tri et les raccourcis. Les niveaux décrivent des constats ; ils ne décident "
        "d\u2019aucune exclusion.</footer>\n"
        f"<script>{_JS}</script>\n</body>\n</html>\n"
    )