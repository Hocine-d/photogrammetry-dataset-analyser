"""Extraction et normalisation des métadonnées via ExifTool.

Lecture par lots : les fichiers sont groupés selon ``client.batch_size`` ;
chaque objet JSON est associé à sa photographie par le champ ``SourceFile``
(jamais par position). Les valeurs numériques proviennent de l'option ``-n``
du client. Les champs optionnels absents valent ``None`` ; font exception
``gps_state`` (``GpsState.ABSENT``), ``warnings`` (tuple vide),
``datetime_parse_failed`` (``False``) et les chaînes brutes ``datetime_raw`` et
``offset_raw`` qui conservent une éventuelle chaîne vide présente dans l'objet
JSON. Aucune date n'est convertie dans un fuseau horaire inventé.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

from core.exceptions import ExifToolError, ExifToolTimeoutError
from core.models import ExifToolRunStatus, GpsData, GpsState
from readers.exiftool_client import ExifToolClient, StayOpenExifTool
from readers.exiftool_pool import ExifToolReadPool

LOGGER = logging.getLogger(__name__)

#: Nombre maximal de processus ExifTool simultanés par défaut. ExifTool (Perl)
#: n'exploite qu'un seul cœur : lancer plusieurs lots en parallèle utilise les
#: autres, tout en conservant le regroupement par lots de ``client.batch_size``.
DEFAULT_MAX_EXIF_WORKERS = 4

#: Période (s) d'attente des lots en mode pool avant de revérifier l'annulation.
_EXIF_CANCEL_POLL_S = 0.2

#: Taille maximale d'un sous-groupe lors de la première étape de sauvetage.
_RESCUE_GROUP_SIZE = 10

#: Timeout par défaut d'un sous-lot dans le pool ``-stay_open`` (s).
_DEFAULT_STAY_OPEN_TIMEOUT_S = 30.0

_ASCII_DIGITS = frozenset("0123456789")


def default_exif_workers() -> int:
    """Nombre de lots ExifTool lus en parallèle (entre 1 et ``DEFAULT_MAX_EXIF_WORKERS``)."""
    return max(1, min(DEFAULT_MAX_EXIF_WORKERS, os.cpu_count() or 1))


_OFFSET_RE = re.compile(r"^([+-])(\d{2}):(\d{2})$")
_DATETIME_FORMATS = ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S")


@dataclass(frozen=True, slots=True)
class ExifData:
    """Métadonnées normalisées d'une photographie.

    Un champ optionnel absent vaut ``None``, sauf ``gps_state``
    (``GpsState.ABSENT``), ``warnings`` (tuple vide) et
    ``datetime_parse_failed`` (``False``).
    """

    relative_path: str
    make: str | None = None
    model: str | None = None
    lens_model: str | None = None
    focal_length_mm: float | None = None
    focal_length_35mm: float | None = None
    aperture_f: float | None = None
    iso: int | None = None
    exposure_time_s: float | None = None
    datetime_original: datetime | None = None
    #: Chaîne brute de ``DateTimeOriginal`` (si non vide ou si l'analyse a échoué).
    datetime_raw: str | None = None
    #: Vrai si ``DateTimeOriginal`` était non ``None`` mais n'a pas pu être interprétée.
    datetime_parse_failed: bool = False
    #: Décalage horaire brut (``OffsetTimeOriginal``), converti en ``str`` si présent.
    offset_raw: str | None = None
    subsec: str | None = None
    orientation_tag: int | None = None
    white_balance: str | None = None
    flash_fired: bool | None = None
    gps: GpsData | None = None
    gps_state: GpsState = GpsState.ABSENT
    #: Type ExifTool normalisé en majuscules (ex. « JPEG »).
    file_type: str | None = None
    width: int | None = None
    height: int | None = None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ExifReadResult:
    """Résultat de la lecture EXIF d'un dataset."""

    #: Métadonnées indexées par nom de fichier (``path.name``).
    data: Mapping[str, ExifData]
    #: État du sous-système ExifTool pour cette exécution.
    status: ExifToolRunStatus
    #: Vrai si la soumission des lots a été interrompue avant la fin (annulation).
    partial: bool = False


def clean_text(value: object) -> str | None:
    """Nettoie une valeur textuelle (``None`` si absente, booléenne ou vide).

    Supprime les espaces aux extrémités et réduit les espaces internes.
    """
    if value is None or isinstance(value, bool):
        return None
    text = " ".join(str(value).split())
    return text or None


def _to_finite_float(value: object) -> float | None:
    """Convertit en ``float`` fini (``None`` si absent, booléen, non numérique ou non fini)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(cast(Any, value))
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _as_float(value: object) -> float | None:
    """Convertit en ``float`` fini strictement positif.

    Retourne ``None`` si la valeur est absente, booléenne, non numérique,
    non finie ou ``<= 0``.
    """
    number = _to_finite_float(value)
    if number is None or number <= 0.0:
        return None
    return number


def _as_signed_float(value: object) -> float | None:
    """Convertit en float fini en CONSERVANT le signe (coordonnées GPS, altitude).

    Contrairement à :func:`_as_float`, zéro et les valeurs négatives sont
    valides : hémisphère sud (latitude < 0), ouest de Greenwich (longitude < 0),
    équateur, altitude 0 ou sous le niveau de la mer. ``None`` seulement si la
    valeur est absente, booléenne, non numérique ou non finie.
    """
    return _to_finite_float(value)


def _as_int(value: object) -> int | None:
    """Convertit en ``int`` strictement positif, uniquement si la valeur est intégrale."""
    number = _to_finite_float(value)
    if number is None or number <= 0.0 or not number.is_integer():
        return None
    return int(number)


def _fast_parse_canonical_datetime(text: str) -> tuple[bool, datetime | None]:
    """Chemin rapide pour les chaînes canoniques de 19 caractères ASCII.

    Retourne ``(True, date_ou_None)`` quand le motif est reconnu (``None`` =
    date invalide) et ``(False, None)`` si le motif ne correspond pas : l'appelant
    bascule alors sur ``strptime`` pour préserver l'acceptation historique des
    formats non paddés.
    """
    if len(text) != 19:
        return False, None
    sep_ok = (
        text[4] == ":"
        and text[7] == ":"
        and text[10] == " "
        and text[13] == ":"
        and text[16] == ":"
    ) or (
        text[4] == "-"
        and text[7] == "-"
        and text[10] == " "
        and text[13] == ":"
        and text[16] == ":"
    )
    if not sep_ok:
        return False, None
    for index, char in enumerate(text):
        if index in (4, 7, 10, 13, 16):
            continue
        if char not in _ASCII_DIGITS:
            return False, None
    try:
        return True, datetime(
            int(text[0:4]),
            int(text[5:7]),
            int(text[8:10]),
            int(text[11:13]),
            int(text[14:16]),
            int(text[17:19]),
        )
    except ValueError:
        return True, None


def parse_exif_datetime(raw: object) -> datetime | None:
    """Analyse une date EXIF sans inventer de fuseau horaire.

    Accepte les formats ``%Y:%m:%d %H:%M:%S`` et ``%Y-%m-%d %H:%M:%S`` (y compris
    les variantes acceptées historiquement par ``strptime`` grâce au repli).
    """
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text or text.startswith("0000"):
        return None
    matched, value = _fast_parse_canonical_datetime(text)
    if matched:
        return value
    for fmt in _DATETIME_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def parse_offset(raw: object) -> timezone | None:
    """Analyse un décalage horaire explicite (« ±HH:MM ») ; ``None`` si absent ou hors format."""
    if raw is None or isinstance(raw, bool):
        return None
    match = _OFFSET_RE.match(str(raw).strip())
    if match is None:
        LOGGER.debug("Décalage horaire EXIF non interprétable : %r", raw)
        return None
    sign, hours_str, minutes_str = match.groups()
    hours = int(hours_str)
    minutes = int(minutes_str)
    if hours > 23 or minutes > 59:
        LOGGER.debug("Décalage horaire EXIF hors bornes : %r", raw)
        return None
    delta = timedelta(hours=hours, minutes=minutes)
    if sign == "-":
        delta = -delta
    try:
        return timezone(delta)
    except ValueError:
        LOGGER.debug("Décalage horaire EXIF invalide : %r", raw)
        return None


def _extract_object_error(obj: Mapping[str, Any]) -> str | None:
    """Première erreur ExifTool non vide de l'objet, sinon ``None``."""
    for key, value in obj.items():
        name = str(key).rsplit(":", 1)[-1]
        if name != "Error" or value is None or isinstance(value, bool):
            continue
        if isinstance(value, (list, tuple)):
            for item in value:
                if item is not None and not isinstance(item, bool):
                    cleaned = str(item).strip()
                    if cleaned:
                        return cleaned
            continue
        cleaned = str(value).strip()
        if cleaned:
            return cleaned
    return None


def _parse_warnings(obj: Mapping[str, Any]) -> tuple[str, ...]:
    warnings: list[str] = []
    for key in ("Warning", "Error"):
        value = obj.get(key)
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, (list, tuple)):
            for item in value:
                if item is not None and not isinstance(item, bool):
                    cleaned = str(item).strip()
                    if cleaned:
                        warnings.append(cleaned)
        else:
            cleaned = str(value).strip()
            if cleaned:
                warnings.append(cleaned)
    return tuple(warnings)


def _parse_flash_fired(value: object) -> bool | None:
    """Détermine si le flash s'est déclenché depuis le bitmask EXIF ``Flash``.

    Avec ``-n``, ExifTool renvoie un entier 7 bits (``0x00..0x7F``) :
    - bit 0 (``0x01``) : 1 = déclenché, 0 = non déclenché (``0`` est valide) ;
    - bit 5 (``0x20``) : 1 = aucune fonction flash sur l'appareil.

    Retourne ``None`` si la valeur est absente, booléenne, non numérique,
    non entière, hors bornes ``[0, 0x7F]`` ou contradictoire (``0x20`` et
    ``0x01`` simultanément).
    """
    number = _to_finite_float(value)
    if number is None or not number.is_integer():
        return None
    code = int(number)
    if code < 0 or code > 0x7F:
        LOGGER.debug("Tag Flash EXIF hors bornes : %r", value)
        return None
    if (code & 0x20) and (code & 0x01):
        LOGGER.debug("Tag Flash EXIF contradictoire : %r", value)
        return None
    return bool(code & 0x01)


def _parse_white_balance(value: object) -> str | None:
    """Normalise la balance des blancs sans inventer de libellé.

    Mappe uniquement les entiers ``0`` et ``1`` sur ``"Auto"`` et ``"Manual"`` ;
    conserve les autres valeurs numériques intégrales en texte, ainsi que les
    valeurs non intégrales sans jamais les tronquer.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        numeric = _to_finite_float(value)
        if numeric is None:
            return None
        if not numeric.is_integer():
            return clean_text(value)
        number = int(numeric)
        if number == 0:
            return "Auto"
        if number == 1:
            return "Manual"
        return str(number)
    return clean_text(value)


_GPS_EMPTY_TEXT_VALUES = frozenset({"", "-", "undef", "n/a"})


def _has_gps_value(value: object) -> bool:
    """Vrai si une valeur GPS est présente et non vide (zéro reste présent)."""
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, str):
        return value.strip().lower() not in _GPS_EMPTY_TEXT_VALUES
    if isinstance(value, (list, tuple)):
        return any(_has_gps_value(item) for item in value)
    if isinstance(value, Mapping):
        return any(_has_gps_value(item) for item in value.values())
    return True


def _gps_tag_name(key: object) -> str:
    return str(key).rpartition(":")[2]


def parse_gps(obj: Mapping[str, Any]) -> tuple[GpsData | None, GpsState]:
    """Détermine l'état GPS : absent, exploitable ou incomplet/non interprétable.

    Dès qu'un tag GPS pertinent est présent avec une valeur non vide sans
    paire latitude/longitude exploitable (altitude seule, direction, etc.),
    l'état est ``INCOMPLETE`` et non ``ABSENT``. La position exactement (0, 0)
    est traitée comme non interprétable : de nombreux appareils et drones
    l'écrivent quand ils n'ont pas de fix GPS (« Null Island », golfe de
    Guinée). Elle fausserait la couverture GPS et les exports. Seule la PAIRE
    nulle est écartée : la latitude 0 (équateur) ou la longitude 0 (méridien
    de Greenwich) seules restent valides.
    """
    has_gps_tag = any(
        _gps_tag_name(key)[:3].upper() == "GPS" and _has_gps_value(value)
        for key, value in obj.items()
    )
    if not has_gps_tag:
        return None, GpsState.ABSENT
    latitude = _as_signed_float(obj.get("GPSLatitude"))
    longitude = _as_signed_float(obj.get("GPSLongitude"))
    if latitude is None or longitude is None:
        return None, GpsState.INCOMPLETE
    if not (-90.0 <= latitude <= 90.0) or not (-180.0 <= longitude <= 180.0):
        LOGGER.warning("Coordonnées GPS hors bornes : position ignorée")
        return None, GpsState.INCOMPLETE
    if latitude == 0.0 and longitude == 0.0:
        LOGGER.debug("Position GPS (0, 0) : valeur de repli sans fix, traitée comme incomplète")
        return None, GpsState.INCOMPLETE
    altitude = _as_signed_float(obj.get("GPSAltitude"))
    return GpsData(latitude=latitude, longitude=longitude, altitude_m=altitude), GpsState.OK


#: Alias conservé pour compatibilité avec les appels existants.
_parse_gps = parse_gps


def normalize_exif_object(obj: Mapping[str, Any], relative_path: str) -> ExifData:
    """Construit un :class:`ExifData` normalisé depuis un objet JSON d'ExifTool."""
    warnings = _parse_warnings(obj)
    datetime_raw = obj.get("DateTimeOriginal")
    if datetime_raw is not None and not isinstance(datetime_raw, str):
        datetime_raw = str(datetime_raw)
    parsed_date = parse_exif_datetime(datetime_raw)
    parse_failed = datetime_raw is not None and parsed_date is None
    offset_raw = obj.get("OffsetTimeOriginal")
    offset_raw = str(offset_raw) if offset_raw is not None else None
    if parsed_date is not None and parsed_date.tzinfo is None and offset_raw is not None:
        tz = parse_offset(offset_raw)
        if tz is not None:
            parsed_date = parsed_date.replace(tzinfo=tz)
        # Décalage non interprétable : la date reste naïve, aucun fuseau inventé.

    gps, gps_state = parse_gps(obj)

    orientation = _as_int(obj.get("Orientation"))
    if orientation is not None and orientation not in range(1, 9):
        LOGGER.debug("Tag Orientation inattendu (%r) pour %s", orientation, relative_path)
        orientation = None

    raw_file_type = clean_text(obj.get("FileType"))
    file_type = raw_file_type.upper() if raw_file_type else None
    width = _as_int(obj.get("ImageWidth"))
    height = _as_int(obj.get("ImageHeight"))

    raw_subsec = obj.get("SubSecTimeOriginal")
    if raw_subsec is not None and not isinstance(raw_subsec, bool):
        subsec = str(raw_subsec).strip() or None
    else:
        subsec = None

    iso = _as_int(obj.get("ISO"))
    if iso is None:
        iso = _as_int(obj.get("PhotographicSensitivity"))

    return ExifData(
        relative_path=relative_path,
        make=clean_text(obj.get("Make")),
        model=clean_text(obj.get("Model")),
        lens_model=clean_text(obj.get("LensModel")),
        focal_length_mm=_as_float(obj.get("FocalLength")),
        focal_length_35mm=_as_float(obj.get("FocalLengthIn35mmFormat")),
        aperture_f=_as_float(obj.get("FNumber")),
        iso=iso,
        exposure_time_s=_as_float(obj.get("ExposureTime")),
        datetime_original=parsed_date,
        datetime_raw=datetime_raw if parse_failed else (datetime_raw or None),
        datetime_parse_failed=parse_failed,
        offset_raw=offset_raw,
        subsec=subsec,
        orientation_tag=orientation,
        white_balance=_parse_white_balance(obj.get("WhiteBalance")),
        flash_fired=_parse_flash_fired(obj.get("Flash")),
        gps=gps,
        gps_state=gps_state,
        file_type=file_type,
        width=width,
        height=height,
        warnings=warnings,
    )


def _source_key(path: Path) -> str:
    """Clé normalisée d'association ``SourceFile`` (casse et séparateurs normalisés)."""
    return os.path.normcase(os.path.normpath(str(path)))


@dataclass(frozen=True, slots=True)
class _BatchOutcome:
    """Issue de la lecture d'un lot (construite dans un thread, exploitée par l'appelant)."""

    payload: list | None = None
    timed_out: bool = False
    error: str | None = None


def _read_one_batch(client: ExifToolClient, batch: Sequence[Path]) -> _BatchOutcome:
    """Lit un lot ; encapsule timeouts, erreurs ExifTool et OSError dans :class:`_BatchOutcome`."""
    try:
        return _BatchOutcome(payload=client.read_json_batch(batch))
    except ExifToolTimeoutError:
        return _BatchOutcome(timed_out=True)
    except (ExifToolError, OSError) as exc:
        return _BatchOutcome(error=str(exc))


def _merge_batch(
    batch: Sequence[Path], payload: Sequence[Any], data: dict[str, ExifData]
) -> tuple[tuple[Path, ...], tuple[tuple[Path, str], ...]]:
    """Associe chaque objet JSON à sa photographie par ``SourceFile``.

    L'association ne se fait jamais par position ; les résultats sont
    indexés par ``path.name``. Retourne les fichiers sans entrée correspondante
    et les fichiers dont l'objet ExifTool porte une erreur explicite ; seules
    les métadonnées valides sont ajoutées à ``data``.
    """
    by_source: dict[str, Mapping[str, Any]] = {}
    for obj in payload:
        if not isinstance(obj, dict):
            continue
        source_file = obj.get("SourceFile")
        source_path: Path | None = None
        if isinstance(source_file, Path):
            if source_file.parts:
                source_path = source_file
        elif isinstance(source_file, str) and source_file.strip():
            source_path = Path(source_file)
        if source_path is not None:
            by_source[_source_key(source_path)] = obj
        else:
            LOGGER.debug("Objet ExifTool sans SourceFile valide ignoré : %r", obj)
    missing: list[Path] = []
    errored: list[tuple[Path, str]] = []
    for path in batch:
        obj = by_source.get(_source_key(path))
        if obj is None:
            # Une omission ne doit jamais passer pour une absence de métadonnées.
            LOGGER.debug("Aucune entrée ExifTool pour %s", path.name)
            missing.append(path)
            continue
        error = _extract_object_error(obj)
        if error is not None:
            LOGGER.warning("Erreur ExifTool pour %s : %s", path.name, error)
            errored.append((path, error))
            continue
        data[path.name] = normalize_exif_object(obj, path.name)
    return tuple(missing), tuple(errored)


def _batch_failure_cause(
    missing: Sequence[Path], errored: Sequence[tuple[Path, str]]
) -> str:
    """Cause explicite d'un lot partiellement en échec."""
    if missing and errored:
        return (
            "réponse ExifTool incomplète : "
            f"{len(missing)} fichier(s) sans SourceFile, "
            f"{len(errored)} fichier(s) en erreur ({errored[0][1][:120]})"
        )
    if errored:
        return (
            "erreur ExifTool par fichier : "
            f"{len(errored)} fichier(s) en erreur ({errored[0][1][:120]})"
        )
    return (
        "réponse ExifTool incomplète : "
        f"{len(missing)} fichier(s) sans SourceFile"
    )


@dataclass(frozen=True, slots=True)
class _FailedFile:
    """Échec résiduel d'un fichier (``path`` complet conservé pour la relecture)."""

    path: Path
    kind: str  # "missing" | "errored" | "transport"
    message: str = ""


@dataclass(frozen=True, slots=True)
class _PoolChunkResult:
    """Issue normalisée d'un sous-lot exécuté dans un worker du pool."""

    start: int
    batch: tuple[Path, ...]
    data: dict[str, ExifData]
    missing: tuple[Path, ...]
    errored: tuple[tuple[Path, str], ...]
    timed_out: bool = False
    transport_error: str | None = None

    @property
    def transport_failed(self) -> bool:
        return self.timed_out or self.transport_error is not None

    @property
    def transport_cause(self) -> str:
        if self.timed_out:
            return "timeout après relance (exiftool_timeout)"
        return f"erreur d'exécution : {self.transport_error}"


def _batch_size_from_client(client: Any, chunk_size: int | None = None) -> int:
    if (
        chunk_size is not None
        and isinstance(chunk_size, int)
        and not isinstance(chunk_size, bool)
        and chunk_size >= 1
    ):
        return chunk_size
    raw_batch = getattr(client, "batch_size", None)
    return (
        max(1, raw_batch)
        if isinstance(raw_batch, int) and not isinstance(raw_batch, bool)
        else 200
    )


def _status_from_residual(
    residual: Mapping[str, _FailedFile],
    data: Mapping[str, ExifData],
    chunk_by_start: Mapping[int, Sequence[Path]],
    start_of_name: Mapping[str, int],
) -> ExifToolRunStatus:
    """Construit un ``ExifToolRunStatus`` déterministe (jamais de fichier présent dans ``data``)."""
    effective = {
        name: entry for name, entry in residual.items() if name not in data
    }
    starts = sorted({start_of_name[name] for name in effective if name in start_of_name})
    failures: dict[int, tuple[str, tuple[Path, ...]]] = {}
    for start in starts:
        names_here = {
            name
            for name in effective
            if start_of_name.get(name) == start
        }
        failed_paths = tuple(
            p for p in chunk_by_start.get(start, ()) if p.name in names_here
        )
        if not failed_paths:
            continue
        entries = [effective[p.name] for p in failed_paths]
        missing_like = [
            e.path for e in entries if e.kind != "errored"
        ]
        errored_pairs = [
            (e.path, e.message) for e in entries if e.kind == "errored"
        ]
        if not errored_pairs and all(e.kind == "transport" for e in entries):
            chunk_cause = entries[0].message or "timeout après relance (exiftool_timeout)"
        else:
            chunk_cause = _batch_failure_cause(missing_like, errored_pairs)
        failures[start] = (chunk_cause, failed_paths)

    ordered = sorted(failures)
    affected = tuple(
        p.name for start in ordered for p in failures[start][1]
    )
    final_cause = failures[ordered[-1]][0] if ordered else None
    return ExifToolRunStatus(
        available=True,
        failed_batches=len(failures),
        cause=final_cause,
        affected_files=affected,
    )


def _read_exif_classic(
    client: ExifToolClient,
    batches: Sequence[tuple[int, Sequence[Path]]],
    workers: int,
    total: int,
    cancel_check: Callable[[], bool] | None,
    on_batch_done: Callable[[int, int], None] | None,
    *,
    rescue_on_failure: bool,
    batch_size: int,
    start_of_name: Mapping[str, int],
) -> ExifReadResult:
    data: dict[str, ExifData] = {}
    partial = False
    failures: dict[int, tuple[str, Sequence[Path]]] = {}
    residual: dict[str, _FailedFile] = {}
    chunk_by_start = {start: batch for start, batch in batches}
    done_files = 0
    next_index = 0
    pending: dict[Future[_BatchOutcome], tuple[int, Sequence[Path]]] = {}

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="exif-batch") as pool:
        while next_index < len(batches) or pending:
            while next_index < len(batches) and len(pending) < workers:
                if cancel_check is not None and cancel_check():
                    partial = True
                    next_index = len(batches)
                    break
                start, batch = batches[next_index]
                next_index += 1
                pending[pool.submit(_read_one_batch, client, batch)] = (start, batch)
            if not pending:
                break
            finished, _ = wait(
                pending,
                timeout=_EXIF_CANCEL_POLL_S,
                return_when=FIRST_COMPLETED,
            )
            for future in finished:
                start, batch = pending.pop(future)
                outcome = future.result()
                if outcome.timed_out:
                    if rescue_on_failure:
                        for path in batch:
                            residual[path.name] = _FailedFile(
                                path, "transport", "timeout après relance (exiftool_timeout)"
                            )
                    else:
                        failures[start] = (
                            "timeout après relance (exiftool_timeout)",
                            batch,
                        )
                    LOGGER.error(
                        "Lot EXIF abandonné après timeout : %d fichiers marqués exiftool_timeout",
                        len(batch),
                    )
                elif outcome.error is not None:
                    if rescue_on_failure:
                        cause_txt = f"erreur d'exécution : {outcome.error}"
                        for path in batch:
                            residual[path.name] = _FailedFile(path, "transport", cause_txt)
                    else:
                        failures[start] = (f"erreur d'exécution : {outcome.error}", batch)
                    LOGGER.error("Lot EXIF en échec : %s", outcome.error)
                else:
                    missing, errored = _merge_batch(
                        batch, outcome.payload or [], data
                    )
                    if rescue_on_failure:
                        for path in missing:
                            residual[path.name] = _FailedFile(path, "missing")
                        for path, err_msg in errored:
                            residual[path.name] = _FailedFile(path, "errored", err_msg)
                    elif missing or errored:
                        failed_keys = set(missing) | {path for path, _ in errored}
                        failed_paths = tuple(
                            path for path in batch if path in failed_keys
                        )
                        failures[start] = (
                            _batch_failure_cause(missing, errored),
                            failed_paths,
                        )
                        if missing:
                            LOGGER.error(
                                "Lot EXIF incomplet : %d fichier(s) sans entrée SourceFile",
                                len(missing),
                            )
                        if errored:
                            LOGGER.error(
                                "Lot EXIF en erreur : %d fichier(s) en erreur (%s)",
                                len(errored),
                                errored[0][1][:200],
                            )
                done_files += len(batch)
                if on_batch_done is not None:
                    on_batch_done(min(done_files, total), total)

    if rescue_on_failure:
        if not partial and residual and not (cancel_check and cancel_check()):
            partial = _rescue_classic(
                client, residual, data, cancel_check, batch_size
            )
        status = _status_from_residual(residual, data, chunk_by_start, start_of_name)
    else:
        ordered = sorted(failures)
        affected = tuple(path.name for start in ordered for path in failures[start][1])
        cause = failures[ordered[-1]][0] if ordered else None
        status = ExifToolRunStatus(
            available=True,
            failed_batches=len(failures),
            cause=cause,
            affected_files=affected,
        )
    return ExifReadResult(data=data, status=status, partial=partial)


def _record_group_outcome(
    group_paths: Sequence[Path],
    payload: Sequence[Any],
    data: dict[str, ExifData],
    residual: dict[str, _FailedFile],
) -> None:
    sub_data: dict[str, ExifData] = {}
    missing, errored = _merge_batch(group_paths, payload, sub_data)
    for name, exif_data in sub_data.items():
        data[name] = exif_data
        residual.pop(name, None)
    for path in missing:
        residual[path.name] = _FailedFile(path, "missing")
    for path, err_msg in errored:
        residual[path.name] = _FailedFile(path, "errored", err_msg)


def _rescue_classic(
    client: ExifToolClient,
    residual: dict[str, _FailedFile],
    data: dict[str, ExifData],
    cancel_check: Callable[[], bool] | None,
    batch_size: int,
) -> bool:
    """Sauvetage séquentiel (mode classique avec ``rescue_on_failure=True``)."""
    to_retry = sorted(
        (e for e in residual.values() if e.kind != "errored"),
        key=lambda e: str(e.path),
    )
    group_size = max(1, min(_RESCUE_GROUP_SIZE, batch_size))
    individual_todo: list[Path] = []
    for start in range(0, len(to_retry), group_size):
        if cancel_check is not None and cancel_check():
            return True
        group = [e.path for e in to_retry[start : start + group_size]]
        outcome = _read_one_batch(client, group)
        if outcome.payload is not None:
            _record_group_outcome(group, outcome.payload, data, residual)
            for path in group:
                if path.name not in data and path.name in residual:
                    individual_todo.append(path)
        else:
            individual_todo.extend(group)

    for path in individual_todo:
        if cancel_check is not None and cancel_check():
            return True
        outcome = _read_one_batch(client, [path])
        if outcome.payload is not None:
            _record_group_outcome([path], outcome.payload, data, residual)
        elif outcome.timed_out:
            residual[path.name] = _FailedFile(
                path, "transport", "timeout après relance (exiftool_timeout)"
            )
        else:
            residual[path.name] = _FailedFile(
                path, "transport", f"erreur d'exécution : {outcome.error}"
            )
    return False


def _read_command_args(paths: Sequence[Path], extra_args: Sequence[str]) -> list[str]:
    args = ["-charset", "filename=utf8", "-json", "-n", *extra_args]
    for path in paths:
        raw = str(path)
        if not path.is_absolute() and raw.startswith(("-", "#")):
            raw = os.path.join(".", raw)
        args.append(raw)
    return args


def read_json_via_session(
    session: StayOpenExifTool,
    paths: Sequence[Path],
    extra_args: Sequence[str] = (),
    *,
    timeout_seconds: float | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> list[Any]:
    """Lit un lot de fichiers en JSON numérique sur une session ``-stay_open`` active.

    Même protocole et mêmes options de base que ``ExifToolClient.read_json_batch``
    (``-charset filename=utf8 -json -n``), sans lancement d'un nouveau processus
    ni écriture d'argfile temporaire. Lève ``ExifToolTimeoutError`` en cas de
    timeout (après arrêt confirmé du processus par ``StayOpenExifTool``) et
    ``ExifToolError`` sur erreur de protocole ou sortie JSON invalide. Les objets
    ``Error`` par ``SourceFile`` restent traités par l'appelant.
    """
    args = _read_command_args(paths, extra_args)
    prev_timeout = getattr(session, "_timeout", None)
    can_override = (
        isinstance(session, StayOpenExifTool) and timeout_seconds is not None
    )
    if can_override and timeout_seconds is not None:
        session._timeout = float(timeout_seconds)
    try:
        result = session.execute(args, cancel_check=cancel_check)
    finally:
        if can_override and prev_timeout is not None:
            session._timeout = prev_timeout
    raw_output = result.output or ""
    if not raw_output.strip():
        raise ExifToolError("Sortie ExifTool vide (lecture -stay_open).")
    try:
        payload = json.loads(raw_output)
    except json.JSONDecodeError as exc:
        raise ExifToolError(
            f"Sortie JSON d'ExifTool illisible (-stay_open) : {exc}"
        ) from exc
    if not isinstance(payload, list):
        raise ExifToolError("Sortie JSON d'ExifTool inattendue (racine non liste).")
    return payload


def _make_pool_read_task(
    start: int,
    batch: Sequence[Path],
    timeout_seconds: float,
    cancel_check: Callable[[], bool] | None,
) -> Callable[[StayOpenExifTool], _PoolChunkResult]:
    batch_tuple = tuple(batch)

    def run(session: StayOpenExifTool) -> _PoolChunkResult:
        try:
            payload = read_json_via_session(
                session,
                batch_tuple,
                (),
                timeout_seconds=timeout_seconds,
                cancel_check=cancel_check,
            )
        except ExifToolTimeoutError:
            return _PoolChunkResult(
                start, batch_tuple, {}, (), (), timed_out=True
            )
        except (ExifToolError, OSError) as exc:
            return _PoolChunkResult(
                start, batch_tuple, {}, (), (), transport_error=str(exc)
            )
        sub_data: dict[str, ExifData] = {}
        missing, errored = _merge_batch(batch_tuple, payload, sub_data)
        return _PoolChunkResult(
            start, batch_tuple, sub_data, missing, errored
        )

    return run


def _run_pool_tasks(
    pool: ExifToolReadPool,
    tasks: Sequence[Callable[[Any], _PoolChunkResult]],
    workers: int,
    cancel_check: Callable[[], bool] | None,
    *,
    on_result: Callable[[_PoolChunkResult], None] | None = None,
) -> tuple[list[_PoolChunkResult], bool]:
    """Soumet à fenêtre bornée vers le pool ; retourne résultats ordonnés et annulation.

    ``on_result`` est appelé sur le thread appelant dès qu'une tâche termine
    (sans attendre la fin des autres), pour une progression en temps réel.
    """
    total = len(tasks)
    if total == 0:
        return [], False
    effective_workers = max(1, min(workers, total))
    window = max(2, 2 * effective_workers)
    pending: dict[Future[_PoolChunkResult], int] = {}
    completed: dict[int, _PoolChunkResult] = {}
    next_index = 0
    cancelled = False

    while next_index < total or pending:
        while not cancelled and next_index < total and len(pending) < window:
            if cancel_check is not None and cancel_check():
                cancelled = True
                break
            current = next_index
            next_index += 1
            pending[pool.submit(tasks[current])] = current

        if cancelled:
            for future in list(pending):
                if future.cancel():
                    del pending[future]
        if not pending:
            break

        finished, _ = wait(
            pending, timeout=_EXIF_CANCEL_POLL_S, return_when=FIRST_COMPLETED
        )
        for future in finished:
            index = pending.pop(future)
            result = future.result()
            completed[index] = result
            if on_result is not None:
                on_result(result)
        if not cancelled and cancel_check is not None and cancel_check():
            cancelled = True

    ordered = [completed[i] for i in sorted(completed)]
    return ordered, cancelled


def _read_exif_via_pool(
    client: ExifToolClient,
    batches: Sequence[tuple[int, Sequence[Path]]],
    workers: int,
    total: int,
    cancel_check: Callable[[], bool] | None,
    on_batch_done: Callable[[int, int], None] | None,
    *,
    timeout_seconds: float,
    chunk_size: int,
    rescue_on_failure: bool,
    pool: ExifToolReadPool | None = None,
) -> ExifReadResult:
    data: dict[str, ExifData] = {}
    residual: dict[str, _FailedFile] = {}
    partial = False
    chunk_by_start = {start: batch for start, batch in batches}
    start_of_name = {
        p.name: start for start, batch in batches for p in batch
    }
    timeout_s = (
        timeout_seconds
        if timeout_seconds > 0 and math.isfinite(timeout_seconds)
        else _DEFAULT_STAY_OPEN_TIMEOUT_S
    )
    recycle_tasks = max(50, 20_000 // max(1, chunk_size))
    done_files = 0

    def report_round1_done(res: _PoolChunkResult) -> None:
        nonlocal done_files
        done_files += len(res.batch)
        if on_batch_done is not None:
            on_batch_done(min(done_files, total), total)

    with (
        contextlib.nullcontext(pool)
        if pool is not None
        else ExifToolReadPool.from_client(
            client,
            workers,
            timeout_seconds=timeout_s,
            recycle_after_tasks=recycle_tasks,
        )
    ) as active_pool:
        pool_workers = max(1, min(workers, active_pool.max_workers))
        # Vague 1 : sous-lots réguliers, normalisation exécutée dans les workers.
        round1_tasks = [
            _make_pool_read_task(start, batch, timeout_s, cancel_check)
            for start, batch in batches
        ]
        round1_results, cancelled = _run_pool_tasks(
            active_pool,
            round1_tasks,
            pool_workers,
            cancel_check,
            on_result=report_round1_done,
        )
        partial = cancelled
        transport_failed_batches: list[tuple[int, tuple[Path, ...]]] = []
        round3_by_name: dict[str, Path] = {}

        for res in round1_results:
            if res.transport_failed:
                if rescue_on_failure and not partial:
                    transport_failed_batches.append((res.start, res.batch))
                for path in res.batch:
                    residual[path.name] = _FailedFile(
                        path, "transport", res.transport_cause
                    )
            else:
                data.update(res.data)
                for path, err_msg in res.errored:
                    residual[path.name] = _FailedFile(path, "errored", err_msg)
                for path in res.missing:
                    if path.name not in data:
                        residual[path.name] = _FailedFile(path, "missing")
                        if rescue_on_failure and not partial:
                            round3_by_name[path.name] = path

        # Vague 2 : sous-groupes de taille réduite issus des lots en échec transport.
        if rescue_on_failure and not partial and transport_failed_batches:
            group_todos: list[list[Path]] = []
            group_starts: list[int] = []
            group_timeout = min(timeout_s, 15.0)
            for start, batch in transport_failed_batches:
                step = max(1, min(_RESCUE_GROUP_SIZE, len(batch)))
                for offset in range(0, len(batch), step):
                    group_todos.append(list(batch[offset : offset + step]))
                    group_starts.append(start)
            group_tasks = [
                _make_pool_read_task(group_starts[i], group, group_timeout, cancel_check)
                for i, group in enumerate(group_todos)
            ]
            group_results, group_cancelled = _run_pool_tasks(
                active_pool, group_tasks, pool_workers, cancel_check
            )
            if group_cancelled:
                partial = True
            for res in group_results:
                if res.transport_failed:
                    for path in res.batch:
                        residual[path.name] = _FailedFile(
                            path, "transport", res.transport_cause
                        )
                        round3_by_name[path.name] = path
                else:
                    for name, exif_data in res.data.items():
                        data[name] = exif_data
                        residual.pop(name, None)
                        round3_by_name.pop(name, None)
                    for path, err_msg in res.errored:
                        residual[path.name] = _FailedFile(path, "errored", err_msg)
                        round3_by_name.pop(path.name, None)
                    for path in res.missing:
                        if path.name not in data:
                            residual[path.name] = _FailedFile(path, "missing")
                            round3_by_name[path.name] = path

        # Vague 3 : relecture individuelle parallèle des seuls fichiers non résolus.
        if rescue_on_failure and not partial and round3_by_name:
            individual_timeout = min(timeout_s, 20.0)
            ind_paths = list(round3_by_name.values())
            ind_tasks = [
                _make_pool_read_task(
                    start_of_name.get(path.name, 0),
                    [path],
                    individual_timeout,
                    cancel_check,
                )
                for path in ind_paths
            ]
            ind_results, ind_cancelled = _run_pool_tasks(
                active_pool, ind_tasks, pool_workers, cancel_check
            )
            if ind_cancelled:
                partial = True
            for res in ind_results:
                path = res.batch[0]
                if not res.transport_failed:
                    found = res.data.get(path.name)
                    if found is not None:
                        data[path.name] = found
                        residual.pop(path.name, None)
                        continue
                    explicit_err = next(
                        (
                            msg
                            for p, msg in res.errored
                            if p.name == path.name
                        ),
                        None,
                    )
                    if explicit_err is not None:
                        residual[path.name] = _FailedFile(
                            path, "errored", explicit_err
                        )
                    else:
                        residual[path.name] = _FailedFile(path, "missing")
                else:
                    residual[path.name] = _FailedFile(
                        path, "transport", res.transport_cause
                    )

    status = _status_from_residual(residual, data, chunk_by_start, start_of_name)
    return ExifReadResult(data=data, status=status, partial=partial)


def read_exif_metadata(
    source: Path,
    candidates: Sequence[Path],
    client: ExifToolClient | None,
    cancel_check: Callable[[], bool] | None = None,
    on_batch_done: Callable[[int, int], None] | None = None,
    max_workers: int | None = None,
    *,
    use_stay_open_pool: bool = False,
    chunk_size: int | None = None,
    stay_open_timeout_seconds: float | None = None,
    rescue_on_failure: bool = False,
    pool: ExifToolReadPool | None = None,
) -> ExifReadResult:
    """Lit les métadonnées de tous les candidats par lots (``source`` inutilisé).

    - ``client`` absent ou non disponible : mode limité, aucune donnée,
      ``status.available = False`` ;
    - ``use_stay_open_pool=True`` : lecture sur un pool de processus ExifTool
      ``-stay_open`` persistants (``max_workers`` processus simultanés), avec
      normalisation JSON dans les threads workers et sauvetage des lots en
      échec (sous-groupes puis fichiers individuels) afin d'isoler les fichiers
      pathologiques au lieu de faire échouer tout un lot ; annulation sondée au
      plus toutes les ``0,2`` s lors des attentes de lots ;
    - mode historique par ``read_json_batch`` (``use_stay_open_pool=False``) :
      ``rescue_on_failure=True`` active en outre le sauvetage en sous-groupes ;
    - ``chunk_size`` fixe la taille des lots (sinon ``client.batch_size``) ;
    - ``pool`` fournit un pool ``ExifToolReadPool`` externe (éventuellement déjà
      pré-chauffé, géré par l'appelant qui reste responsable de son ``close()``) :
      il active le chemin ``stay_open`` sans fermer le pool à la sortie ;
    - ``on_batch_done(done_files, total)`` est appelé depuis le thread appelant
      avec un cumul croissant, **au fil de la terminaison des lots** (en temps
      réel dans les chemins parallèles).
    """
    if client is None or not client.available:
        LOGGER.warning("ExifTool absent ou non fonctionnel : analyse EXIF en mode limité")
        return ExifReadResult(
            data={},
            status=ExifToolRunStatus(
                available=False, cause="ExifTool absent ou non fonctionnel (mode limité)"
            ),
        )

    total = len(candidates)
    if total == 0:
        return ExifReadResult(
            data={},
            status=ExifToolRunStatus(available=True),
            partial=False,
        )

    if cancel_check is not None and cancel_check():
        return ExifReadResult(
            data={},
            status=ExifToolRunStatus(available=True),
            partial=True,
        )

    batch_size = _batch_size_from_client(
        client, chunk_size if (use_stay_open_pool or pool is not None) else None
    )
    batches = [
        (start, candidates[start : start + batch_size])
        for start in range(0, total, batch_size)
    ]
    workers = max(1, min(int(max_workers or default_exif_workers()), len(batches)))
    start_of_name = {
        p.name: start for start, batch in batches for p in batch
    }

    if pool is not None or (use_stay_open_pool and hasattr(client, "stay_open")):
        timeout_s = (
            float(stay_open_timeout_seconds)
            if stay_open_timeout_seconds is not None
            else _DEFAULT_STAY_OPEN_TIMEOUT_S
        )
        return _read_exif_via_pool(
            client,
            batches,
            workers,
            total,
            cancel_check,
            on_batch_done,
            timeout_seconds=timeout_s,
            chunk_size=batch_size,
            rescue_on_failure=rescue_on_failure,
            pool=pool,
        )

    return _read_exif_classic(
        client,
        batches,
        workers,
        total,
        cancel_check,
        on_batch_done,
        rescue_on_failure=rescue_on_failure,
        batch_size=batch_size,
        start_of_name=start_of_name,
    )
