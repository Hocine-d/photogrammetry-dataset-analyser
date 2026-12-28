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

import logging
import math
import os
import re
from collections.abc import Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

from core.exceptions import ExifToolError, ExifToolTimeoutError
from core.models import ExifToolRunStatus, GpsData, GpsState
from readers.exiftool_client import ExifToolClient

LOGGER = logging.getLogger(__name__)

#: Nombre maximal de processus ExifTool simultanés par défaut. ExifTool (Perl)
#: n'exploite qu'un seul cœur : lancer plusieurs lots en parallèle utilise les
#: autres, tout en conservant le regroupement par lots de ``client.batch_size``.
DEFAULT_MAX_EXIF_WORKERS = 4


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
    gps: GpsData | None = None
    gps_state: GpsState = GpsState.ABSENT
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


def parse_exif_datetime(raw: object) -> datetime | None:
    """Analyse une date EXIF sans inventer de fuseau horaire.

    Accepte les formats ``%Y:%m:%d %H:%M:%S`` et ``%Y-%m-%d %H:%M:%S``.
    """
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text or text.startswith("0000"):
        return None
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
    return str(key).rsplit(":", 1)[-1]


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
        _gps_tag_name(key).upper().startswith("GPS") and _has_gps_value(value)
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

    file_type = clean_text(obj.get("FileType"))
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


def read_exif_metadata(
    source: Path,
    candidates: Sequence[Path],
    client: ExifToolClient | None,
    cancel_check=None,
    on_batch_done=None,
    max_workers: int | None = None,
) -> ExifReadResult:
    """Lit les métadonnées de tous les candidats par lots (``source`` inutilisé).

    - ``client`` absent ou non disponible : mode limité, aucune donnée,
      ``status.available = False`` ;
    - timeout après relance ou erreur ``ExifToolError`` / ``OSError`` d'un lot :
      les fichiers du lot sont ajoutés à ``status.affected_files``,
      ``status.cause`` retient la cause du dernier lot en échec par position,
      et la lecture poursuit avec les autres lots ;
    - réponse sans entrée ``SourceFile`` correspondante ou objet portant une
      ``Error`` explicite : les données valides du lot sont conservées, les
      fichiers concernés sont ajoutés à ``status.affected_files`` et le lot est
      compté en échec ;
    - annulation coopérative entre deux lots : aucun nouveau lot n'est lancé
      (``partial = True``), les lots déjà en cours se terminent et leurs
      données sont conservées ;
    - concurrence et progression : jusqu'à ``max_workers`` lots lus
      simultanément (si ``None`` ou ``0``, repli sur :func:`default_exif_workers`,
      borné au nombre de lots et à ``>= 1`` ; ``1`` = séquentiel).
      ``on_batch_done(done_files, total)`` est appelé depuis le thread appelant
      avec un cumul croissant.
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

    raw_batch = getattr(client, "batch_size", None)
    batch_size = (
        max(1, raw_batch)
        if isinstance(raw_batch, int) and not isinstance(raw_batch, bool)
        else 200
    )
    batches = [
        (start, candidates[start : start + batch_size]) for start in range(0, total, batch_size)
    ]
    workers = max(1, min(int(max_workers or default_exif_workers()), len(batches)))

    data: dict[str, ExifData] = {}
    partial = False
    #: Échecs indexés par position de départ du lot : résultat déterministe quel
    #: que soit l'ordre d'arrivée des lots.
    failures: dict[int, tuple[str, Sequence[Path]]] = {}
    done_files = 0
    next_index = 0
    pending: dict[Future[_BatchOutcome], tuple[int, Sequence[Path]]] = {}

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="exif-batch") as pool:
        while next_index < len(batches) or pending:
            # Alimente les emplacements libres, en consultant l'annulation avant chaque lot.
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
            finished, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in finished:
                start, batch = pending.pop(future)
                outcome = future.result()
                if outcome.timed_out:
                    failures[start] = ("timeout après relance (exiftool_timeout)", batch)
                    LOGGER.error(
                        "Lot EXIF abandonné après timeout : %d fichiers marqués exiftool_timeout",
                        len(batch),
                    )
                elif outcome.error is not None:
                    failures[start] = (f"erreur d'exécution : {outcome.error}", batch)
                    LOGGER.error("Lot EXIF en échec : %s", outcome.error)
                else:
                    missing, errored = _merge_batch(batch, outcome.payload or [], data)
                    if missing or errored:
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

    ordered = sorted(failures)
    affected = [path.name for start in ordered for path in failures[start][1]]
    cause = failures[ordered[-1]][0] if ordered else None
    status = ExifToolRunStatus(
        available=True,
        failed_batches=len(failures),
        cause=cause,
        affected_files=tuple(affected),
    )
    return ExifReadResult(data=data, status=status, partial=partial)