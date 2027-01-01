"""Formatage pur des plages et sessions temporelles (sans dépendance Qt).

Partagé par le tableau de bord (``gui/results_view.py``), le Profil dataset
(``gui/profile_view.py``) et le rapport HTML exporté
(``services/report_generator.py``). Les dates naïves et les dates avec fuseau
sont volontairement partitionnées ; une plage globale n'est jamais calculée
entre les deux bases.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from types import MappingProxyType

from core.models import PhotoRecord, is_naive_datetime

_MUTED = "#9aa3b2"
_AMBER = "#f59e0b"

#: Bases temporelles reconnues (mêmes clés que ``TemporalCohort.base``).
NAIVE_BASE = "naive"
AWARE_BASE = "offset-aware"

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)


def refine_with_subsec(dt: datetime, subsec: str | None) -> datetime:
    """Affine une date avec SubSecTimeOriginal (chaîne de chiffres ASCII uniquement).

    Toute valeur absente, non textuelle, non ASCII ou contenant un caractère
    autre qu'un chiffre est ignorée : ``dt`` est retournée inchangée.
    """
    if not isinstance(subsec, str) or not subsec.isascii() or not subsec.isdigit():
        return dt
    microseconds = int(subsec.ljust(6, "0")[:6])
    return dt.replace(microsecond=microseconds)


def temporal_base(dt: datetime) -> str:
    """Base temporelle de ``dt`` : ``"naive"`` (sans fuseau) ou ``"offset-aware"``."""
    return NAIVE_BASE if is_naive_datetime(dt) else AWARE_BASE


def temporal_axis_seconds(dt: datetime) -> float:
    """Coordonnée de ``dt`` sur un axe temporel, sans dépendre du fuseau du poste.

    Une date naïve est lue à son heure murale (interprétée comme UTC, sans
    conversion ni règle d'heure d'été) ; une date offset-aware est ramenée à
    l'instant UTC réel. Deux bases ne doivent jamais partager le même axe.
    """
    if is_naive_datetime(dt):
        reference = dt.replace(tzinfo=UTC)
    else:
        reference = dt.astimezone(UTC)
    return (reference - _EPOCH_UTC).total_seconds()


def format_temporal_axis(seconds: float, fmt: str) -> str:
    """Formate une coordonnée de :func:`temporal_axis_seconds` en UTC.

    Pour une date naïve, l'heure murale d'origine est ainsi restituée telle
    quelle. Retourne ``"—"`` pour une valeur non finie ou hors de la plage des
    dates représentables, sans jamais passer par le fuseau local du poste.
    """
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(value):
        return "—"
    try:
        moment = _EPOCH_UTC + timedelta(seconds=value)
        return moment.strftime(fmt)
    except (OverflowError, ValueError):
        return "—"


def preferred_time_base(naive_count: int, aware_count: int) -> str:
    """Base affichée par défaut sur un axe unique : le groupe majoritaire.

    À égalité (y compris sans date), la base ``"offset-aware"`` est retenue.
    """
    return AWARE_BASE if aware_count >= naive_count else NAIVE_BASE


#: Plancher (s) séparant deux sessions du profil, même à cadence lente.
SESSION_MIN_GAP_SECONDS = 1800.0
#: Facteur appliqué à la médiane haute des Δt positifs.
SESSION_GAP_FACTOR = 4.0
#: Nombre minimal de Δt positifs pour que la médiane adaptative soit utilisée.
SESSION_MEDIAN_MIN_DELTAS = 3
#: Nombre maximal de sessions détaillées dans la carte du profil.
MAX_PROFILE_SESSIONS = 5


@dataclass(frozen=True, slots=True)
class TimeSession:
    """Suite contiguë de photographies d'une même base temporelle."""

    base: str
    photos: tuple[PhotoRecord, ...]


@dataclass(frozen=True, slots=True)
class SessionSplit:
    """Résultat de la segmentation temporelle d'un ensemble de photos."""

    sessions: tuple[TimeSession, ...]
    undated_count: int
    suspicious_dates: tuple[datetime, ...]
    naive_count: int
    aware_count: int

    @property
    def mixed_bases(self) -> bool:
        return self.naive_count > 0 and self.aware_count > 0


def _grey(text: str, *, styled: bool = True) -> str:
    if not styled:
        return text
    return f"<span style='color:{_MUTED};'>{text}</span>"


def _amber(text: str, *, styled: bool = True) -> str:
    if not styled:
        return text
    return f"<span style='color:{_AMBER};'>{text}</span>"


def _format_datetime(moment: datetime, with_seconds: bool = False) -> str:
    text = (
        f"{moment.day:02d}/{moment.month:02d}/{moment.year:04d} "
        f"{moment.hour:02d}:{moment.minute:02d}"
    )
    return f"{text}:{moment.second:02d}" if with_seconds else text


def _format_date(moment: datetime) -> str:
    return f"{moment.day:02d}/{moment.month:02d}/{moment.year:04d}"


def _format_end_overnight(moment: datetime, with_seconds: bool = False) -> str:
    text = f"{moment.day:02d}/{moment.month:02d} {moment.hour:02d}:{moment.minute:02d}"
    return f"{text}:{moment.second:02d}" if with_seconds else text


def format_duration(seconds: float) -> str:
    """Durée courte au format de la carte « Plage temporelle ».

    ``< 90 s`` en secondes entières, puis minutes arrondies, heures avec
    minutes sur deux chiffres si nécessaire (``2 h 05``). Retourne ``"—"``
    pour une valeur non numérique ou non finie.
    """
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(value):
        return "—"
    value = max(0.0, value)
    if value < 90:
        return f"{int(value)} s"
    minutes = int(round(value / 60))
    hours, remainder = divmod(minutes, 60)
    if hours:
        return f"{hours} h" if remainder == 0 else f"{hours} h {remainder:02d}"
    return f"{remainder} min"


def _is_suspicious(moment: datetime, today: date) -> bool:
    return (
        moment.year <= 2000
        or moment.date() > today + timedelta(days=1)
    )


def _modifiers(
    undated: int, dated_count: int, suspicious: bool, *, styled: bool = True
) -> str:
    parts: list[str] = []
    if undated > 0 and dated_count >= 1:
        parts.append(f"(+ {undated} sans date)")
    if suspicious:
        parts.append("· horloge suspecte ?")
    if not parts:
        return ""
    return f" {_amber(' '.join(parts), styled=styled)}"


def _format_time_range_impl(
    photos: Sequence[PhotoRecord], today: date | None, *, styled: bool
) -> str:
    reference = today or date.today()
    undated = 0
    naive: list[datetime] = []
    aware: list[datetime] = []
    for photo in photos:
        moment = photo.datetime_original
        if not isinstance(moment, datetime):
            undated += 1
            continue
        if is_naive_datetime(moment):
            naive.append(moment)
        else:
            aware.append(moment)

    if not naive and not aware:
        return _grey("Aucune", styled=styled)

    dated_count = len(naive) + len(aware)
    suspicious = any(
        _is_suspicious(moment, reference)
        for moment in (*naive, *aware)
    )
    suffix = _modifiers(undated, dated_count, suspicious, styled=styled)

    if naive and aware:
        base = _amber(
            f"Fuseaux mixtes ({len(naive)} sans / {len(aware)} avec)",
            styled=styled,
        )
        return base + suffix

    values = naive or aware
    start = min(values)
    end = max(values)
    span = end - start
    base = format_time_range_span(start, end)
    if span > timedelta(days=15) and (span > timedelta(days=30) or suspicious):
        base = _amber(base, styled=styled)
    return base + suffix


def format_time_range_span(
    start: datetime, end: datetime, *, suffix: str = ""
) -> str:
    """Formate une plage entre deux instants comme la carte « Plage temporelle ».

    Une étendue inférieure à 1 s est un instant unique (aucune flèche ni durée).
    Les secondes ne sont affichées que pour une étendue inférieure à 90 s ; la
    durée suit :func:`format_duration` sous 24 h, puis les jours pour une
    étendue de 1 à 15 jours, sans durée au-delà. ``suffix`` (par exemple
    ``" UTC"``) est accolé à l'instant de fin ou à la date de fin.
    """
    span = end - start
    if span < timedelta(seconds=1):
        return _format_datetime(start) + suffix

    if start.date() == end.date():
        with_seconds = span < timedelta(seconds=90)
        start_text = _format_datetime(start, with_seconds)
        end_text = f"{end.hour:02d}:{end.minute:02d}"
        if with_seconds:
            end_text += f":{end.second:02d}"
        return (
            f"{start_text} → {end_text}{suffix} "
            f"({format_duration(span.total_seconds())})"
        )

    if span < timedelta(hours=24):
        with_seconds = span < timedelta(seconds=90)
        return (
            f"{_format_datetime(start, with_seconds)} → "
            f"{_format_end_overnight(end, with_seconds)}{suffix} "
            f"({format_duration(span.total_seconds())})"
        )

    if span <= timedelta(days=15):
        days = int(round(span.total_seconds() / 86400))
        return f"{_format_date(start)} → {_format_date(end)}{suffix} ({days} j)"

    return f"{_format_date(start)} → {_format_date(end)}{suffix}"


def format_time_range(
    photos: Sequence[PhotoRecord], today: date | None = None
) -> str:
    """Retourne le HTML de la carte « Plage temporelle ».

    Les photographies sans date sont comptées à part. Les bases naïve et
    consciente du fuseau ne sont jamais comparées entre elles.
    """
    return _format_time_range_impl(photos, today, styled=True)


def format_time_range_text(
    photos: Sequence[PhotoRecord], today: date | None = None
) -> str:
    """Même plage que :func:`format_time_range`, sans balises de couleur."""
    return _format_time_range_impl(photos, today, styled=False)


def adaptive_gap_threshold_from_deltas(deltas: Sequence[float]) -> float:
    """Calcule le seuil adaptatif de coupure de session (en secondes).

    Vaut ``max(SESSION_MIN_GAP_SECONDS, SESSION_GAP_FACTOR × médiane haute)`` ;
    la médiane haute des écarts strictement positifs n'est utilisée qu'à partir
    de ``SESSION_MEDIAN_MIN_DELTAS`` valeurs, sinon le plancher de 30 minutes
    s'applique seul.
    """
    positive = sorted(delta for delta in deltas if delta > 0)
    reference = (
        positive[len(positive) // 2]
        if len(positive) >= SESSION_MEDIAN_MIN_DELTAS
        else 0.0
    )
    return max(SESSION_MIN_GAP_SECONDS, reference * SESSION_GAP_FACTOR)


def _ordered_deltas(
    entries: Sequence[tuple[datetime, PhotoRecord]],
) -> tuple[list[tuple[datetime, PhotoRecord]], list[float]]:
    ordered = sorted(entries, key=lambda item: (item[0], item[1].relative_path))
    deltas = [
        (ordered[index + 1][0] - ordered[index][0]).total_seconds()
        for index in range(len(ordered) - 1)
    ]
    return ordered, deltas


def _collect_valid_entries(
    photos: Sequence[PhotoRecord], today: date | None = None
) -> tuple[dict[str, list[tuple[datetime, PhotoRecord]]], int, list[datetime], int, int]:
    """Partitionne les photographies par base temporelle en écartant les dates suspectes."""
    reference = today or date.today()
    undated = 0
    suspicious: list[datetime] = []
    naive_count = 0
    aware_count = 0
    entries: dict[str, list[tuple[datetime, PhotoRecord]]] = {
        NAIVE_BASE: [],
        AWARE_BASE: [],
    }
    for photo in photos:
        moment = photo.datetime_original
        if not isinstance(moment, datetime):
            undated += 1
            continue
        is_naive = is_naive_datetime(moment)
        if is_naive:
            naive_count += 1
        else:
            aware_count += 1
        if _is_suspicious(moment, reference):
            suspicious.append(moment)
            continue
        refined = refine_with_subsec(moment, getattr(photo, "subsec", None))
        entries[NAIVE_BASE if is_naive else AWARE_BASE].append((refined, photo))
    return entries, undated, suspicious, naive_count, aware_count


def _split_base_sessions(
    entries: list[tuple[datetime, PhotoRecord]],
) -> list[list[PhotoRecord]]:
    """Découpe les entrées d'une base en sessions selon le seuil adaptatif.

    Le seuil vaut ``max(SESSION_MIN_GAP_SECONDS, SESSION_GAP_FACTOR × médiane
    haute)`` ; la médiane n'est utilisée qu'à partir de
    ``SESSION_MEDIAN_MIN_DELTAS`` écarts positifs, sinon le plancher de
    30 minutes s'applique seul. Une coupure a lieu quand ``Δt > seuil``.
    """
    if not entries:
        return []
    ordered, deltas = _ordered_deltas(entries)
    threshold = adaptive_gap_threshold_from_deltas(deltas)
    sessions: list[list[PhotoRecord]] = [[ordered[0][1]]]
    for index, delta in enumerate(deltas):
        if delta > threshold:
            sessions.append([ordered[index + 1][1]])
        else:
            sessions[-1].append(ordered[index + 1][1])
    return sessions


def adaptive_session_gaps_by_base(
    photos: Sequence[PhotoRecord], today: date | None = None
) -> Mapping[str, float]:
    """Retourne le seuil adaptatif de session (s) pour chaque base temporelle.

    Utilise le même partitionnement (dates naïves / avec fuseau séparées) et
    la même exclusion des dates suspectes que :func:`split_time_sessions`.
    Les bases vides ou sans ``SESSION_MEDIAN_MIN_DELTAS`` écarts positifs
    reçoivent le plancher ``SESSION_MIN_GAP_SECONDS``.
    """
    entries, _undated, _suspicious, _naive_count, _aware_count = _collect_valid_entries(
        photos, today=today
    )
    thresholds: dict[str, float] = {}
    for base in (NAIVE_BASE, AWARE_BASE):
        base_entries = entries[base]
        if len(base_entries) < 2:
            thresholds[base] = SESSION_MIN_GAP_SECONDS
        else:
            _, deltas = _ordered_deltas(base_entries)
            thresholds[base] = adaptive_gap_threshold_from_deltas(deltas)
    return MappingProxyType(thresholds)


def default_session_gap_seconds(
    photos: Sequence[PhotoRecord], today: date | None = None
) -> float:
    """Seuil de session initial unique (s) pour les vues à réglage global.

    Retourne le seuil adaptatif du seul groupe daté non suspect ; en cas de
    mélange entre dates naïves et avec fuseau, retourne le seuil du groupe
    majoritaire (effectif non suspect), ou ``SESSION_MIN_GAP_SECONDS`` (30 min)
    en cas d'égalité ou d'absence de dates valides.
    """
    entries, _undated, _suspicious, _naive_count, _aware_count = _collect_valid_entries(
        photos, today=today
    )
    naive_entries = entries[NAIVE_BASE]
    aware_entries = entries[AWARE_BASE]
    if not naive_entries and not aware_entries:
        return SESSION_MIN_GAP_SECONDS
    if len(naive_entries) > len(aware_entries):
        chosen = naive_entries
    elif len(aware_entries) > len(naive_entries):
        chosen = aware_entries
    else:
        return SESSION_MIN_GAP_SECONDS
    if len(chosen) < 2:
        return SESSION_MIN_GAP_SECONDS
    _, deltas = _ordered_deltas(chosen)
    return adaptive_gap_threshold_from_deltas(deltas)


def split_time_sessions(
    photos: Sequence[PhotoRecord], today: date | None = None
) -> SessionSplit:
    """Sépare les photographies par base temporelle puis en sessions.

    Les dates sans fuseau et avec fuseau sont partitionnées sans jamais être
    comparées. Les dates suspectes (année ≤ 2000 ou postérieure à
    ``today + 1 jour``) sont exclues des sessions et comptabilisées à part.
    Les Δt sont calculés sur les dates raffinées par ``SubSecTimeOriginal``.
    """
    entries, undated, suspicious, naive_count, aware_count = _collect_valid_entries(
        photos, today=today
    )

    sessions: list[TimeSession] = []
    for base in (NAIVE_BASE, AWARE_BASE):
        for grouped in _split_base_sessions(entries[base]):
            sessions.append(TimeSession(base=base, photos=tuple(grouped)))
    return SessionSplit(
        sessions=tuple(sessions),
        undated_count=undated,
        suspicious_dates=tuple(suspicious),
        naive_count=naive_count,
        aware_count=aware_count,
    )


def format_time_sessions(
    photos: Sequence[PhotoRecord], today: date | None = None
) -> tuple[str, ...]:
    """Lignes HTML de la carte « Acquisition et exposition » du profil.

    Retourne une ligne compacte pour une session unique, une ligne par session
    (``Session i · N photographies : plage``) au-delà, plafonnée à
    ``MAX_PROFILE_SESSIONS``, puis les compteurs de dates sans date ou
    suspectes. Les bases naïve et offset-aware mélangées produisent le même
    message ``Fuseaux mixtes`` que la carte ``Plage temporelle``. Aucune ligne
    tant qu'aucune photographie n'est datée.
    """
    reference = today or date.today()
    split = split_time_sessions(photos, today=reference)
    if split.naive_count == 0 and split.aware_count == 0:
        return ()

    lines: list[str] = []
    if split.mixed_bases:
        lines.append(
            _amber(
                f"Fuseaux mixtes ({split.naive_count} sans / "
                f"{split.aware_count} avec)"
            )
        )
    elif len(split.sessions) == 1:
        lines.append(format_time_range(split.sessions[0].photos, today=reference))
    elif split.sessions:
        for index, session in enumerate(split.sessions[:MAX_PROFILE_SESSIONS], start=1):
            count = len(session.photos)
            plural = "s" if count > 1 else ""
            lines.append(
                f"Session {index} · {count} photographie{plural} : "
                f"{format_time_range(session.photos, today=reference)}"
            )
        hidden = len(split.sessions) - MAX_PROFILE_SESSIONS
        if hidden > 0:
            plural = "s" if hidden > 1 else ""
            lines.append(
                _grey(f"+ {hidden} autre{plural} session{plural}")
            )

    if split.undated_count > 0:
        count = split.undated_count
        plural = "s" if count > 1 else ""
        lines.append(_amber(f"{count} photographie{plural} sans date"))
    if split.suspicious_dates:
        count = len(split.suspicious_dates)
        if count == 1:
            lines.append(
                _amber(
                    f"1 date suspecte ignorée : {_format_date(split.suspicious_dates[0])}"
                )
            )
        else:
            lines.append(_amber(f"{count} dates suspectes ignorées"))
    return tuple(lines)


def format_time_sessions_prose_sections(
    photos: Sequence[PhotoRecord], today: date | None = None
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Phrases de la synthèse d'exécution, séparées en deux groupes.

    Retourne ``(sessions_ou_plage, complements)`` :

    - ``sessions_ou_plage`` : phrase de plage compacte pour une session
      unique, phrases ``Session i · N photographies : …`` pour plusieurs,
      ou ``Fuseaux mixtes (N sans / M avec).`` ;
    - ``complements`` : ``N autre(s) session(s) non détaillée(s).``,
      ``N photographie(s) sans date.`` et ``N date(s) suspecte(s)…``.

    Même découpage, mêmes exclusions et mêmes plafonds que
    :func:`format_time_sessions`. Aucun groupe tant qu'aucune photographie
    n'est datée.
    """
    reference = today or date.today()
    split = split_time_sessions(photos, today=reference)
    if split.naive_count == 0 and split.aware_count == 0:
        return (), ()

    main: list[str] = []
    complements: list[str] = []
    if split.mixed_bases:
        main.append(
            f"Fuseaux mixtes ({split.naive_count} sans / {split.aware_count} avec)."
        )
    elif len(split.sessions) == 1:
        session = split.sessions[0]
        count = len(session.photos)
        plural = "s" if count > 1 else ""
        main.append(
            f"{count} photographie{plural} : "
            f"{format_time_range_text(session.photos, today=reference)}."
        )
    elif split.sessions:
        for index, session in enumerate(split.sessions[:MAX_PROFILE_SESSIONS], start=1):
            count = len(session.photos)
            plural = "s" if count > 1 else ""
            main.append(
                f"Session {index} · {count} photographie{plural} : "
                f"{format_time_range_text(session.photos, today=reference)}."
            )
        hidden = len(split.sessions) - MAX_PROFILE_SESSIONS
        if hidden > 0:
            plural = "s" if hidden > 1 else ""
            complements.append(
                f"{hidden} autre{plural} session{plural} non détaillée{plural}."
            )

    if split.undated_count > 0:
        count = split.undated_count
        plural = "s" if count > 1 else ""
        complements.append(f"{count} photographie{plural} sans date.")
    if split.suspicious_dates:
        count = len(split.suspicious_dates)
        if count == 1:
            complements.append(
                f"1 date suspecte ignorée : {_format_date(split.suspicious_dates[0])}."
            )
        else:
            complements.append(f"{count} dates suspectes ignorées.")
    return tuple(main), tuple(complements)


def format_time_sessions_prose(
    photos: Sequence[PhotoRecord], today: date | None = None
) -> tuple[str, ...]:
    """Phrases de la synthèse d'exécution du rapport HTML.

    Version plate de :func:`format_time_sessions_prose_sections` : phrases
    de sessions/plage suivies des compléments (autres sessions, sans date,
    dates suspectes). Aucune phrase tant qu'aucune photographie n'est datée.
    """
    main, complements = format_time_sessions_prose_sections(photos, today=today)
    return (*main, *complements)