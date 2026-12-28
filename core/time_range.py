"""Formatage pur des plages et sessions temporelles (sans dépendance Qt).

Partagé par le tableau de bord (``gui/results_view.py``), le Profil dataset
(``gui/profile_view.py``) et le rapport HTML exporté
(``services/report_generator.py``). Les dates naïves et les dates avec fuseau
sont volontairement partitionnées ; une plage globale n'est jamais calculée
entre les deux bases.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from core.models import PhotoRecord

_MUTED = "#9aa3b2"
_AMBER = "#f59e0b"


def refine_with_subsec(dt: datetime, subsec: str | None) -> datetime:
    """Affine une date avec SubSecTimeOriginal (chaîne de chiffres ASCII uniquement).

    Toute valeur absente, non textuelle, non ASCII ou contenant un caractère
    autre qu'un chiffre est ignorée : ``dt`` est retournée inchangée.
    """
    if not isinstance(subsec, str) or not subsec.isascii() or not subsec.isdigit():
        return dt
    microseconds = int(subsec.ljust(6, "0")[:6])
    return dt.replace(microsecond=microseconds)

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


def _format_duration(span: timedelta) -> str:
    seconds = span.total_seconds()
    if seconds < 90:
        return f"{int(seconds)} s"
    minutes = int(round(seconds / 60))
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
        if moment.tzinfo is None:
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

    if span < timedelta(seconds=1):
        return _format_datetime(start) + suffix

    if start.date() == end.date():
        with_seconds = span < timedelta(seconds=90)
        start_text = _format_datetime(start, with_seconds)
        end_text = f"{end.hour:02d}:{end.minute:02d}"
        if with_seconds:
            end_text += f":{end.second:02d}"
        base = f"{start_text} → {end_text} ({_format_duration(span)})"
        return base + suffix

    if span < timedelta(hours=24):
        with_seconds = span < timedelta(seconds=90)
        base = (
            f"{_format_datetime(start, with_seconds)} → "
            f"{_format_end_overnight(end, with_seconds)} "
            f"({_format_duration(span)})"
        )
        return base + suffix

    if span <= timedelta(days=15):
        days = int(round(span.total_seconds() / 86400))
        base = f"{_format_date(start)} → {_format_date(end)} ({days} j)"
        return base + suffix

    base = f"{_format_date(start)} → {_format_date(end)}"
    if span > timedelta(days=30) or suspicious:
        base = _amber(base, styled=styled)
    return base + suffix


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
    ordered = sorted(entries, key=lambda item: (item[0], item[1].relative_path))
    deltas = [
        (ordered[index + 1][0] - ordered[index][0]).total_seconds()
        for index in range(len(ordered) - 1)
    ]
    positive = sorted(delta for delta in deltas if delta > 0)
    reference = (
        positive[len(positive) // 2]
        if len(positive) >= SESSION_MEDIAN_MIN_DELTAS
        else 0.0
    )
    threshold = max(SESSION_MIN_GAP_SECONDS, reference * SESSION_GAP_FACTOR)
    sessions: list[list[PhotoRecord]] = [[ordered[0][1]]]
    for index, delta in enumerate(deltas):
        if delta > threshold:
            sessions.append([ordered[index + 1][1]])
        else:
            sessions[-1].append(ordered[index + 1][1])
    return sessions


def split_time_sessions(
    photos: Sequence[PhotoRecord], today: date | None = None
) -> SessionSplit:
    """Sépare les photographies par base temporelle puis en sessions.

    Les dates sans fuseau et avec fuseau sont partitionnées sans jamais être
    comparées. Les dates suspectes (année ≤ 2000 ou postérieure à
    ``today + 1 jour``) sont exclues des sessions et comptabilisées à part.
    Les Δt sont calculés sur les dates raffinées par ``SubSecTimeOriginal``.
    """
    reference = today or date.today()
    undated = 0
    suspicious: list[datetime] = []
    naive_count = 0
    aware_count = 0
    entries: dict[str, list[tuple[datetime, PhotoRecord]]] = {
        "naive": [],
        "offset-aware": [],
    }
    for photo in photos:
        moment = photo.datetime_original
        if not isinstance(moment, datetime):
            undated += 1
            continue
        is_naive = moment.tzinfo is None
        if is_naive:
            naive_count += 1
        else:
            aware_count += 1
        if _is_suspicious(moment, reference):
            suspicious.append(moment)
            continue
        refined = refine_with_subsec(moment, getattr(photo, "subsec", None))
        entries["naive" if is_naive else "offset-aware"].append((refined, photo))

    sessions: list[TimeSession] = []
    for base in ("naive", "offset-aware"):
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