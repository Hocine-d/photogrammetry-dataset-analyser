"""Module EXIF : export GPS, suppression GPS, suppression des métadonnées.

Isolé du moteur d'analyse : opère sur les fichiers du dataset,
jamais sur les objets PhotoRecord, et n'est jamais invoqué par l'analyse ni
par la préparation.

Export GPS — document de terrain :
* fichier unique dans `<source>/<prep_dir>/reports/` (`_prep` par défaut),
  nommé `geolocalisation_<dataset>_<AAAA-MM-JJ_HHhMMmSSs>[_N].csv`, créé en
  mode « x » : jamais de troncature, jamais d'écrasement ;
* périmètre de LECTURE = racine seule (hors sous-dossiers et liens),
  formats photo non écrivables inclus (`GPS_READ_EXTENSIONS`) ;
* une ligne par photographie, y compris sans GPS (`absent`) et y compris
  illisible (`unknown`) : le dénominateur reste calculable ;
* seize colonnes autoportantes, aucune valeur inventée, aucun hachage.

Suppression GPS — le périmètre se définit par la DONNÉE :
position, altitude, cap, heure du fix, précision. EXIF (IFD GPS entier),
XMP-exif (énumération explicite), XMP drone (coordonnées et altitudes DJI).
Les MakerNotes sont DÉTECTÉES et SIGNALÉES (`failed_residual_gps`), jamais
réécrites.

Suppression des métadonnées — `-all=` avec l'exclusion
`--ICC_Profile:all` retire EXIF, XMP, IPTC, Photoshop, MakerNotes,
commentaires et vignettes intégrées tout en préservant le profil ICC
(que `-all=` supprimerait sinon). Sa présence est comparée avant/après :
s'il disparaît malgré l'exclusion, `failed_icc_lost` le signale.

Traçabilité — EMPREINTE PARTIELLE avant/après :
* l'empreinte partielle (`compute_integrity_fingerprint`) suffit : l'EXIF
  d'un JPEG vit dans les premiers kilo-octets, donc une édition modifie
  la taille et la tête et est détectée sans hacher tout le fichier ;
* après toute tentative d'écriture, l'empreinte après est calculée MÊME
  EN CAS D'ÉCHEC : un échec peut survenir après une écriture partielle, et
  c'est précisément là que l'état final compte ;
* l'empreinte est ici un CONSTAT d'audit, pas une condition d'exécution
  (contrairement à la préparation, où elle garde la fraîcheur). Indisponible
  → colonne vide et avertissement journalisé, jamais une valeur inventée ;
* le journal est append-only : deux schémas de colonnes ne cohabitent jamais
  dans un même fichier (voir `_resolve_journal_path`) ; les I/O Python de
  balayage, journaux et exports utilisent `extended_path()` pour les chemins longs.
  Sa fermeture est garantie même si la session échoue ; une erreur finale de
  `flush`/`fsync`/`close` n'est supprimée que si une autre exception est active.
  Toute relance exige l'arrêt confirmé de l'ancien processus.

Trois invariants :
1. même lentille de contrôle : pour ``strip_gps``, détection préalable et
   vérification finale emploient toutes deux ``_GPS_SCAN_ARGS`` ; pour
   ``strip_all``, la prélecture vérifie le profil ICC (``_ICC_SCAN_ARGS``)
   puis la vérification finale relit toutes les métadonnées
   (``_METADATA_SCAN_ARGS``) ;
2. la vérification est EXHAUSTIVE (groupes entiers), pas échantillonnée ;
3. l'EFFET est vérifié avant le TEXTE.

Écriture `-stay_open` avec `-overwrite_original`, timeout borné et relance
unique, annulation coopérative. Formats écrivables : JPEG et TIFF pour
GPS, JPEG seul pour la suppression des métadonnées.

Points ouverts, à vérifier sur échantillon réel : `-all=` peut retirer le
segment Adobe APP14 (drapeau de transformation colorimétrique) et ne couvre
pas nécessairement le JFIF (densité, vignette éventuelle). Tous deux relèvent
de familles techniques non descriptives (`JFIF`, `APP14`) et sont exclus
du contrôle, au même titre que `File`.
"""
from __future__ import annotations

import csv
import logging
import math
import os
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from core.exceptions import ExifToolError, ExifToolTimeoutError
from core.models import ExifEditSummary, GpsData, GpsState, camera_display_label
from core.paths import extended_path
from readers.exiftool_client import ExifToolClient, StayOpenResult
from readers.exiftool_reader import _parse_gps
from readers.file_fingerprint import compute_integrity_fingerprint, fsync_directory
from services.dataset_preparer import resolve_subdir
from services.file_operations import ensure_directory

if TYPE_CHECKING:
    from _csv import Writer

LOGGER = logging.getLogger(__name__)

#: Extensions autorisées en écriture.
GPS_WRITE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".tif", ".tiff"})
STRIP_ALL_EXTENSIONS = frozenset({".jpg", ".jpeg"})

#: Extensions pour lesquelles une lecture GPS est tentée (export).
GPS_READ_EXTENSIONS = frozenset({
    ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp",
    ".heic", ".heif", ".cr2", ".cr3", ".nef", ".arw", ".dng",
    ".rw2", ".orf", ".raf",
})

#: Colonnes du CSV de traçabilité (empreinte partielle, pas SHA-256 complet :
#: le nom des colonnes suit le contenu, jamais l'inverse).
MAPPING_COLUMNS: tuple[str, ...] = (
    "timestamp", "relative_path", "operation",
    "fingerprint_before", "fingerprint_after",
    "operation_result", "operation_error",
)

#: Schéma historique (SHA-256 intégral). Détecté pour ne jamais ajouter des
#: empreintes partielles sous un en-tête qui annonce des hash complets.
_LEGACY_MAPPING_COLUMNS: tuple[str, ...] = (
    "timestamp", "relative_path", "operation", "sha256_before", "sha256_after",
    "operation_result", "operation_error",
)

#: Noms du journal : principal, puis repli si l'en-tête existant diffère de
#: MAPPING_COLUMNS. Aucun fichier existant n'est renommé ni tronqué.
JOURNAL_FILENAME = "exif_edit_mapping.csv"
JOURNAL_FILENAME_V2 = "exif_edit_mapping_v2.csv"
_UTF8_BOM = b"\xef\xbb\xbf"

GPS_EXPORT_COLUMNS: tuple[str, ...] = (
    "dataset", "exported_at", "relative_path", "camera",
    "gps_state", "gps_issue",
    "latitude", "longitude", "altitude_m", "altitude_ref",
    "gps_source", "gps_dop", "gps_h_positioning_error_m", "gps_measure_mode",
    "gps_img_direction", "gps_img_direction_ref",
)

#: Vocabulaire fermé des états GPS du document.
GPS_STATE_OK = "ok"
GPS_STATE_INCOMPLETE = "incomplete"
GPS_STATE_ABSENT = "absent"
GPS_STATE_UNKNOWN = "unknown"

_NON_REINJECTABLE_STATES = frozenset({GPS_STATE_ABSENT, GPS_STATE_UNKNOWN})

RESULT_DONE = "done"
RESULT_NO_GPS = "skipped_no_gps"
RESULT_UNSUPPORTED = "skipped_unsupported"
RESULT_PERMISSION = "failed_permission"
RESULT_IO = "failed_io"
RESULT_OTHER = "failed_other"
#: Écriture effectuée, mais des données de localisation subsistent.
RESULT_RESIDUAL_GPS = "failed_residual_gps"
#: Métadonnées supprimées, mais le profil colorimétrique a disparu.
RESULT_ICC_LOST = "failed_icc_lost"

#: Texte de confirmation obligatoire pour la suppression des métadonnées.
STRIP_ALL_CONFIRMATION = "SUPPRIMER"

# ---------------------------------------------------------------------------
# Vocabulaire de la donnée de localisation.
# ---------------------------------------------------------------------------
_POSITION_TAGS = frozenset({"GPSLatitude", "GPSLongitude", "GPSAltitude"})

#: Tags de localisation dont le nom ne commence PAS par « GPS » (XMP drone).
_LOCATION_TAGS_WITHOUT_GPS_PREFIX = frozenset({"AbsoluteAltitude", "RelativeAltitude"})

#: Tags GPS du namespace XMP-exif, énumérés explicitement. La garantie vient
#: de la vérification exhaustive, pas de l'exhaustivité de cette liste.
_XMP_EXIF_GPS_TAGS: tuple[str, ...] = (
    "GPSAltitude", "GPSAltitudeRef", "GPSAreaInformation",
    "GPSDOP", "GPSDateStamp",
    "GPSDestBearing", "GPSDestBearingRef",
    "GPSDestDistance", "GPSDestDistanceRef",
    "GPSDestLatitude", "GPSDestLatitudeRef",
    "GPSDestLongitude", "GPSDestLongitudeRef",
    "GPSDifferential", "GPSHPositioningError",
    "GPSImgDirection", "GPSImgDirectionRef",
    "GPSLatitude", "GPSLatitudeRef",
    "GPSLongitude", "GPSLongitudeRef",
    "GPSMapDatum", "GPSMeasureMode", "GPSProcessingMethod",
    "GPSSatellites", "GPSSpeed", "GPSSpeedRef",
    "GPSStatus", "GPSTimeStamp", "GPSTrack", "GPSTrackRef",
    "GPSVersionID",
)

#: Tags de localisation du namespace XMP drone (DJI et compatibles :
#: « GpsLongtitude » est la coquille historique DJI, « GpsLongitude » celle des
#: firmwares ultérieurs).
_XMP_DRONE_GPS_TAGS: tuple[str, ...] = (
    "GpsLatitude", "GpsLongitude", "GpsLongtitude", "GpsStatus",
    "AbsoluteAltitude", "RelativeAltitude",
)

#: Lentille UNIQUE de détection et de vérification GPS.
_GPS_SCAN_ARGS: tuple[str, ...] = (
    "-G0", "-a",
    "-gps:all",
    "-XMP:all",
    "-MakerNotes:all",
    "-Error", "-Warning",
)

#: Arguments de suppression GPS : IFD EXIF entier, puis énumération XMP.
_GPS_DELETE_ARGS: tuple[str, ...] = (
    "-gps:all=",
    *(f"-XMP-exif:{tag}=" for tag in _XMP_EXIF_GPS_TAGS),
    *(f"-XMP-drone-dji:{tag}=" for tag in _XMP_DRONE_GPS_TAGS),
)

# ---------------------------------------------------------------------------
# Vocabulaire des métadonnées descriptives.
# ---------------------------------------------------------------------------
#: `-all=` supprime tous les groupes, y compris le profil ICC : l'exclusion
#: `--ICC_Profile:all` est indispensable pour le préserver (paramètre de
#: rendu, pas métadonnée descriptive). Ne jamais ajouter `-icc_profile:all=`.
_METADATA_DELETE_ARGS: tuple[str, ...] = ("-all=", "--ICC_Profile:all")

_METADATA_SCAN_ARGS: tuple[str, ...] = ("-G0", "-a", "-all", "-Error", "-Warning")

_ICC_SCAN_ARGS: tuple[str, ...] = ("-G0", "-a", "-ICC_Profile:all", "-Error", "-Warning")

#: Familles NON descriptives : structure du fichier, paramètres techniques JPEG
#: ou métadonnées calculées. Les compter comme résiduelles déclarerait à tort
#: des fichiers conformes en échec.
_NON_DESCRIPTIVE_FAMILIES = frozenset({
    "FILE", "COMPOSITE", "EXIFTOOL", "SYSTEM", "JFIF", "APP14",
})

#: Tags demandés par l'export GPS (provenance, précision, appareil).
_GPS_READ_ARGS: tuple[str, ...] = (
    "-G0", "-a",
    "-gps:GPSLatitude", "-gps:GPSLongitude", "-gps:GPSAltitude",
    "-gps:GPSLatitudeRef", "-gps:GPSLongitudeRef", "-gps:GPSAltitudeRef",
    "-gps:GPSDOP", "-gps:GPSMeasureMode",
    "-gps:GPSImgDirection", "-gps:GPSImgDirectionRef",
    "-GPSHPositioningError",
    "-XMP-exif:GPSLatitude", "-XMP-exif:GPSLongitude", "-XMP-exif:GPSAltitude",
    "-XMP-exif:GPSLatitudeRef", "-XMP-exif:GPSLongitudeRef",
    "-XMP-exif:GPSAltitudeRef", "-XMP-exif:GPSDOP", "-XMP-exif:GPSMeasureMode",
    "-XMP-exif:GPSImgDirection", "-XMP-exif:GPSImgDirectionRef",
    "-Make", "-Model",
    "-Error", "-Warning",
)

_MAX_NAME_ATTEMPTS = 100
_FORBIDDEN_CHARS = '\\/:*?"<>|'


# ---------------------------------------------------------------------------
# Helpers purs partagés (export et suppressions).
# ---------------------------------------------------------------------------
def _prep_dir(source: Path, config: Mapping[str, object]) -> Path:
    prep_cfg = config.get("preparation")
    raw = prep_cfg.get("prep_dir") if isinstance(prep_cfg, Mapping) else None
    if raw is None:
        candidate: object = "_prep"
    elif isinstance(raw, str):
        candidate = raw.strip() or "_prep"
    else:
        candidate = raw
    prep_dir, _relative = resolve_subdir(Path(source), candidate, "prep_dir")
    return prep_dir


def _rejected_dir_name(config: Mapping[str, object]) -> str:
    prep_cfg = config.get("preparation")
    raw = prep_cfg.get("move_rejected_to") if isinstance(prep_cfg, Mapping) else None
    name = str(raw).strip() if raw is not None else ""
    return name or "_Rejected"


def _is_missing(value: Any) -> bool:
    """Vrai pour une valeur absente. Zéro n'est jamais une absence."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() in ("", "-", "undef", "n/a")
    return False


def _num(value: Any) -> float | None:
    """Convertit en float fini ; retourne ``None`` aussi sur ``OverflowError``."""
    if _is_missing(value) or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            num = float(value)
        else:
            num = float(str(value).strip())
        return num if math.isfinite(num) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _text(value: Any) -> str:
    if isinstance(value, bool) or _is_missing(value):
        return ""
    if isinstance(value, (list, tuple)):
        parts = [_text(item) for item in value]
        return " | ".join(part for part in parts if part)
    return str(value).strip()


def _fmt(value: float | None, digits: int) -> str:
    return "" if value is None else f"{value:.{digits}f}"


def _split_group(key: str) -> tuple[str | None, str]:
    """Sépare « EXIF:GPSLatitude » en ``(groupe, nom)``.

    Retourne ``(None, key)`` si « : » est absent ou si le nom est vide.
    """
    if ":" not in key:
        return None, key
    group, _, name = key.partition(":")
    if not name:
        return None, key
    return group, name


def _family(group: str | None) -> str:
    """Famille : EXIF, XMP, ``""`` si None, ou le groupe tel quel."""
    if group is None:
        return ""
    upper = group.upper()
    if upper.startswith("XMP"):
        return "XMP"
    if upper in ("EXIF", "GPS", "IFD0", "EXIFIFD"):
        return "EXIF"
    return group


def _preferred(values_by_family: Mapping[str, str]) -> str | None:
    if not values_by_family:
        return None
    if values_by_family.get("EXIF"):
        return values_by_family["EXIF"]
    for family in sorted(values_by_family):
        if values_by_family[family]:
            return values_by_family[family]
    return None


def _is_location_tag(name: str) -> bool:
    return name.upper().startswith("GPS") or name in _LOCATION_TAGS_WITHOUT_GPS_PREFIX


def _stderr_notes(stderr: str) -> tuple[str, str]:
    """Sépare les vraies lignes d'erreur des autres avertissements.

    Une ligne « Warning: … Error parsing … » n'est pas une erreur. Les
    messages d'énumération (« is not defined », « nothing to do ») sont du
    bruit sans effet sur l'opération et ne sont pas consignés.
    """
    errors: list[str] = []
    notes: list[str] = []
    for line in (stderr or "").splitlines():
        text = line.strip()
        if not text:
            continue
        lowered = text.lower()
        if lowered.startswith("error"):
            errors.append(text)
        elif "is not defined" in lowered or "nothing to do" in lowered:
            continue
        else:
            notes.append(text)
    return " | ".join(errors), " | ".join(notes)


@dataclass
class ExifEditCallbacks:
    """Rappels de progression (adaptés en signaux par le Worker)."""

    on_progress: Callable[[int, int, str], None] | None = None
    on_file_processed: Callable[[str, str, str], None] | None = None
    on_error: Callable[[str], None] | None = None


def _emit(callbacks: ExifEditCallbacks | None, name: str, *args: Any) -> None:
    if callbacks is None:
        return
    handler = getattr(callbacks, name, None)
    if handler is not None:
        handler(*args)


def check_strip_all_confirmation(text: str) -> bool:
    """La saisie du mot « SUPPRIMER » est obligatoire (espaces de bord ignorés)."""
    return text.strip() == STRIP_ALL_CONFIRMATION


def _journal_schema(path: Path) -> str:
    """État du journal : ``missing``, ``empty``, ``current``, ``legacy`` ou ``invalid``."""
    path = extended_path(Path(path))
    try:
        with path.open("rb") as raw_fh:
            prefix = raw_fh.read(4)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "invalid"
    if prefix in (b"", _UTF8_BOM):
        return "empty"
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            header = next(csv.reader(handle), [])
    except (OSError, UnicodeDecodeError, csv.Error):
        return "invalid"
    cleaned = tuple(cell.strip() for cell in header)
    if cleaned == MAPPING_COLUMNS:
        return "current"
    if cleaned == _LEGACY_MAPPING_COLUMNS:
        return "legacy"
    return "invalid"


def _resolve_journal_path(prep_dir: Path) -> Path:
    """Choisit le journal sans mélanger deux schémas de colonnes.

    Un journal principal historique, inconnu ou illisible reste intact et un
    avertissement redirige vers ``JOURNAL_FILENAME_V2``. Le fichier choisi est
    validé à nouveau par ``_MappingJournal`` avant toute écriture.
    """
    current = prep_dir / JOURNAL_FILENAME
    schema = _journal_schema(current)
    if schema in ("missing", "empty", "current"):
        return current
    alternate = prep_dir / JOURNAL_FILENAME_V2
    if schema == "legacy":
        LOGGER.warning(
            "Journal EXIF : %s porte le schéma historique (SHA-256 intégral). "
            "Il est laissé intact ; les nouvelles sessions (empreinte partielle) "
            "sont écrites dans %s.", JOURNAL_FILENAME, JOURNAL_FILENAME_V2,
        )
    else:
        LOGGER.warning(
            "Journal EXIF : en-tête non reconnu ou illisible dans %s. "
            "Il est laissé intact ; les nouvelles sessions sont écrites dans %s.",
            JOURNAL_FILENAME, JOURNAL_FILENAME_V2,
        )
    return alternate


class _MappingJournal:
    """Journal CSV synchronisé par ligne, dont le schéma est validé avant ouverture."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._fh: TextIO | None = None
        self._writer: Writer | None = None

    @property
    def path(self) -> Path:
        return self._path

    def open(self) -> None:
        path = extended_path(self._path)
        path.parent.mkdir(parents=True, exist_ok=True)
        schema = _journal_schema(path)
        if schema not in ("missing", "empty", "current"):
            raise ExifToolError(
                f"Journal EXIF incompatible ou illisible : {self._path.name} ; "
                "écriture refusée."
            )
        initialize = schema in ("missing", "empty")
        fh: TextIO
        if not initialize:
            with path.open("r+b") as raw_fh:
                raw_fh.seek(-1, os.SEEK_END)
                if raw_fh.read(1) not in (b"\n", b"\r"):
                    raw_fh.write(b"\r\n")
                    raw_fh.flush()
            fh = path.open("a", encoding="utf-8", newline="")
        elif schema == "missing":
            fh = path.open("x", encoding="utf-8-sig", newline="")
        else:
            fh = path.open("w", encoding="utf-8-sig", newline="")

        self._fh = fh
        self._writer = csv.writer(fh, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
        try:
            if initialize:
                self._writer.writerow(MAPPING_COLUMNS)
                self._sync()
        except Exception:
            self.close()
            raise

    def append(self, row: Mapping[str, str]) -> None:
        if self._writer is None:
            raise RuntimeError("Journal non ouvert.")
        self._writer.writerow([row.get(column, "") for column in MAPPING_COLUMNS])
        self._sync()

    def _sync(self) -> None:
        assert self._fh is not None
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def close(self) -> None:
        fh = self._fh
        self._fh = None
        self._writer = None
        if fh is not None:
            error: OSError | None = None
            try:
                fh.flush()
                os.fsync(fh.fileno())
            except OSError as exc:
                error = exc
            finally:
                try:
                    fh.close()
                except OSError as exc:
                    if error is None:
                        error = exc
            if error is not None:
                if sys.exc_info()[0] is None:
                    raise error
                LOGGER.warning(
                    "Fermeture du journal EXIF impossible (%s) : %s",
                    self._path.name,
                    error,
                )


def _write_supported_files(source: Path, extensions: frozenset[str]) -> tuple[list[Path], list[Path]]:
    """Classe les photos de la racine en ``(supportées, non supportées)``.

    Ignore sous-dossiers, liens symboliques, erreurs d'accès et fichiers hors
    extensions photo connues.
    """
    supported: list[Path] = []
    unsupported: list[Path] = []
    known_photo_extensions = GPS_READ_EXTENSIONS | GPS_WRITE_EXTENSIONS | STRIP_ALL_EXTENSIONS
    for entry in sorted(extended_path(source).iterdir(), key=lambda p: p.name):
        try:
            info = os.lstat(entry)
        except FileNotFoundError:
            continue
        except OSError as exc:
            LOGGER.warning("Fichier ignoré (accès impossible pour %s) : %s", entry.name, exc)
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            continue
        ext = entry.suffix.lower()
        if ext in extensions:
            supported.append(entry)
        elif ext in known_photo_extensions:
            unsupported.append(entry)
    return supported, unsupported


def _read_json_in_batches(
    client: ExifToolClient,
    paths: Sequence[Path],
    extra_args: Sequence[str],
    cancel_check: Callable[[], bool] | None = None,
) -> list[Any]:
    """Lit ExifTool par lots avec annulation coopérative entre lots.

    Utilise ``client.batch_size`` (défaut 200, min. 1) et retourne les lots
    déjà lus si ``cancel_check`` devient vrai.
    """
    raw_batch = getattr(client, "batch_size", None)
    batch_size = (
        max(1, raw_batch)
        if isinstance(raw_batch, int) and not isinstance(raw_batch, bool)
        else 200
    )
    payload: list[Any] = []
    for start in range(0, len(paths), batch_size):
        if cancel_check is not None and cancel_check():
            break
        batch = list(paths[start : start + batch_size])
        payload.extend(client.read_json_batch(batch, extra_args=list(extra_args)))
    return payload


def _index_by_source(payload: Sequence[Any]) -> dict[str, dict]:
    """Indexe les objets JSON par chemin normalisé (jamais par position)."""
    indexed: dict[str, dict] = {}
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
            indexed[os.path.normcase(os.path.normpath(str(source_path)))] = obj
    return indexed


def _location_tags_in(obj: Mapping[str, Any]) -> tuple[str, ...]:
    """Tags de localisation présents triés (« Groupe:Tag » ou « Tag »)."""
    found: set[str] = set()
    for key, value in obj.items():
        group, name = _split_group(key)
        if name == "SourceFile" or _is_missing(value):
            continue
        if not _is_location_tag(name):
            continue
        found.add(f"{group}:{name}" if group else name)
    return tuple(sorted(found))


# ---------------------------------------------------------------------------
# Vérifications : une lentille par opération, un résultat de forme commune.
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class _Verification:
    """Ce que la relecture de contrôle a constaté.

    ``icc_present`` vaut None quand l'opération ne concerne pas le rendu.
    """

    remaining: tuple[str, ...] = ()
    icc_present: bool | None = None
    read_error: str = ""


def _object_read_error(obj: Mapping[str, Any]) -> str:
    """Première erreur ExifTool non vide d'un objet JSON."""
    for key, value in obj.items():
        _, name = _split_group(key)
        if name == "Error" and not _is_missing(value):
            return _text(value)
    return ""


def _read_gps_presence(
    client: ExifToolClient,
    paths: Sequence[Path],
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[dict[str, tuple[str, ...]], dict[str, str]]:
    """Retourne les présences GPS connues et les erreurs de lecture distinctes."""
    result: dict[str, tuple[str, ...]] = {}
    errors: dict[str, str] = {}
    if not paths:
        return result, errors
    payload = _read_json_in_batches(client, paths, _GPS_SCAN_ARGS, cancel_check=cancel_check)
    by_source = _index_by_source(payload)
    for path in paths:
        obj = by_source.get(os.path.normcase(os.path.normpath(str(path))))
        if obj is None:
            errors[path.name] = "aucune réponse d'ExifTool pour ce fichier"
            continue
        error = _object_read_error(obj)
        if error:
            errors[path.name] = error
            continue
        result[path.name] = _location_tags_in(obj)
    return result, errors


def _read_icc_presence(
    client: ExifToolClient,
    paths: Sequence[Path],
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[dict[str, bool], dict[str, str]]:
    """Retourne les présences ICC connues et les erreurs de lecture distinctes."""
    result: dict[str, bool] = {}
    errors: dict[str, str] = {}
    if not paths:
        return result, errors
    payload = _read_json_in_batches(client, paths, _ICC_SCAN_ARGS, cancel_check=cancel_check)
    by_source = _index_by_source(payload)
    for path in paths:
        obj = by_source.get(os.path.normcase(os.path.normpath(str(path))))
        if obj is None:
            errors[path.name] = "aucune réponse d'ExifTool pour ce fichier"
            continue
        error = _object_read_error(obj)
        if error:
            errors[path.name] = error
            continue
        present = False
        for key, value in obj.items():
            group, name = _split_group(key)
            if name in ("SourceFile", "Error", "Warning") or _is_missing(value):
                continue
            if (group or "").upper().startswith("ICC"):
                present = True
                break
        result[path.name] = present
    return result, errors


def _verify_gps_removal(client: ExifToolClient, path: Path) -> _Verification:
    """Vérifie la suppression GPS sur l'objet correspondant exactement au fichier."""
    payload = client.read_json_batch([path], extra_args=list(_GPS_SCAN_ARGS))
    obj = _index_by_source(payload).get(
        os.path.normcase(os.path.normpath(str(path)))
    )
    if obj is None:
        return _Verification(
            read_error="relecture ExifTool sans SourceFile correspondant au fichier"
        )
    found = _location_tags_in(obj)
    return _Verification(
        remaining=tuple(sorted(found)),
        read_error=_object_read_error(obj),
    )


def _verify_metadata_removal(client: ExifToolClient, path: Path) -> _Verification:
    """Vérification après suppression des métadonnées : tout est relu.

    Seules les familles descriptives comptent comme résiduelles ; le profil
    ICC est relevé à part pour être comparé à son état d'avant l'écriture.
    Une réponse sans ``SourceFile`` correspondant est une erreur de lecture.
    """
    payload = client.read_json_batch([path], extra_args=list(_METADATA_SCAN_ARGS))
    obj = _index_by_source(payload).get(
        os.path.normcase(os.path.normpath(str(path)))
    )
    if obj is None:
        return _Verification(
            read_error="relecture ExifTool sans SourceFile correspondant au fichier"
        )
    remaining: set[str] = set()
    icc_present = False
    read_error = ""
    for key, value in obj.items():
        group, name = _split_group(key)
        if name in ("SourceFile", "Warning") or _is_missing(value):
            continue
        if name == "Error":
            if not read_error:
                read_error = _text(value)
            continue
        upper = (group or "").upper()
        if upper.startswith("ICC"):
            icc_present = True
            continue
        if upper in _NON_DESCRIPTIVE_FAMILIES:
            continue
        remaining.add(f"{group}:{name}" if group else name)
    return _Verification(
        remaining=tuple(sorted(remaining)),
        icc_present=icc_present,
        read_error=read_error,
    )


class _StayOpenSession:
    """Session d'écriture -stay_open avec relance unique."""

    def __init__(self, client: ExifToolClient, cancel_check: Callable[[], bool]) -> None:
        self._client = client
        self._cancel = cancel_check
        self._process = client.stay_open()
        self.restarts_used = 0

    @property
    def is_running(self) -> bool:
        return bool(getattr(self._process, "is_running", True))

    def start(self) -> bool:
        try:
            self._process.start()
            return True
        except ExifToolError as exc:
            LOGGER.error("Impossible de démarrer ExifTool -stay_open : %s", exc)
            return False

    def execute(self, args: Sequence[str]) -> StayOpenResult:
        return self._process.execute(args, cancel_check=self._cancel)

    def ensure_alive_or_restart(self) -> bool:
        if self.is_running:
            return True
        return self.restart_after_timeout()

    def restart_after_timeout(self) -> bool:
        if self._cancel():
            return False
        if self.restarts_used >= 1:
            LOGGER.error("Relance unique déjà consommée : arrêt propre de l'opération")
            return False
        self.restarts_used += 1
        try:
            self._process.stop()
        except ExifToolError as exc:
            LOGGER.warning("Arrêt de l'ancien processus ExifTool signalé en erreur : %s", exc)
        if self.is_running:
            LOGGER.error("Ancien processus ExifTool encore actif : relance refusée")
            return False
        try:
            self._process = self._client.stay_open()
            self._process.start()
            LOGGER.warning("Processus ExifTool -stay_open relancé une fois")
            return True
        except ExifToolError as exc:
            LOGGER.error("Relance impossible : %s", exc)
            return False

    def close(self) -> None:
        self._process.stop()


def _classify_write_failure(stderr: str) -> str:
    lowered = stderr.lower()
    if "permission" in lowered or "denied" in lowered or "accès" in lowered:
        return RESULT_PERMISSION
    if "error" in lowered:
        return RESULT_OTHER
    return RESULT_IO


def _residual_message(remaining: Sequence[str]) -> str:
    """Formate les tags résiduels (max 6 affichés, ≤ 200 car.).

    Ajoute un avis d'intervention manuelle si des MakerNotes subsistent.
    """
    shown = ", ".join(remaining[:6])
    if len(remaining) > 6:
        shown += f" (+{len(remaining) - 6})"
    message = f"données subsistantes : {shown}"
    if any(item.upper().startswith("MAKERNOTES") for item in remaining):
        message += " — MakerNotes non modifiables sans risque, intervention manuelle"
    return message[:200]


def _write_and_verify(
    session: _StayOpenSession,
    client: ExifToolClient,
    path: Path,
    write_args: Sequence[str],
    verify: Callable[[ExifToolClient, Path], _Verification],
    residual_result: str = RESULT_OTHER,
    icc_before: bool | None = None,
) -> tuple[str, str]:
    """Écrit, puis vérifie l'EFFET avant de lire le TEXTE.

    Ordre des constats : but non atteint (résidus), échec de relecture,
    invariant de rendu violé (profil ICC perdu), erreur d'écriture.
    ``stderr`` n'explique qu'un échec constaté, ou annote une réussite.
    Propage ``ExifToolTimeoutError`` (écriture ou relecture).
    """
    try:
        result = session.execute(
            ["-charset", "filename=utf8", "-overwrite_original", *write_args, str(path)]
        )
    except ExifToolTimeoutError:
        raise
    except ExifToolError as exc:
        return RESULT_OTHER, str(exc)[:200]

    errors, notes = _stderr_notes(result.stderr or "")
    try:
        verification = verify(client, path)
    except ExifToolTimeoutError:
        raise
    except (ExifToolError, OSError) as exc:
        if errors:
            detail = f"{errors[:120]} ; vérification impossible : {exc}"
            return _classify_write_failure(errors), detail[:200]
        return RESULT_IO, f"vérification impossible : {exc}"[:200]

    if verification.remaining:
        message = _residual_message(verification.remaining)
        if errors:
            message = f"{errors[:120]} ; {message}"
        return residual_result, message[:200]
    if verification.read_error:
        if errors:
            detail = f"{errors[:120]} ; relecture impossible : {verification.read_error}"
            return _classify_write_failure(errors), detail[:200]
        return RESULT_IO, f"relecture impossible : {verification.read_error}"[:200]
    if icc_before and verification.icc_present is False:
        return RESULT_ICC_LOST, (
            "profil colorimétrique ICC supprimé : pixels intacts mais le rendu peut changer"
        )
    if errors:
        return _classify_write_failure(errors), errors[:200]
    return RESULT_DONE, notes[:200]


def _timestamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _unprocessed_files(
    paths: Sequence[Path], rows: Sequence[Mapping[str, str]]
) -> tuple[str, ...]:
    """Fichiers candidats ne possédant aucune ligne de journal."""
    handled = {row["relative_path"] for row in rows}
    return tuple(path.name for path in paths if path.name not in handled)


def _summary(
    operation: str,
    rows: Sequence[Mapping[str, str]],
    export_file: Path | None,
    mapping_file: Path,
    *,
    global_error: str = "",
    unprocessed_files: Sequence[str] = (),
) -> ExifEditSummary:
    return ExifEditSummary(
        operation=operation,
        processed_count=sum(1 for r in rows if r["operation_result"] == RESULT_DONE),
        skipped_no_gps_count=sum(1 for r in rows if r["operation_result"] == RESULT_NO_GPS),
        skipped_unsupported_count=sum(1 for r in rows if r["operation_result"] == RESULT_UNSUPPORTED),
        failed_count=sum(1 for r in rows if r["operation_result"].startswith("failed")),
        export_file=export_file,
        mapping_file=mapping_file,
        global_error=global_error,
        unprocessed_files=tuple(unprocessed_files),
    )


# ---------------------------------------------------------------------------
# Export GPS : lecture détaillée, nommage unique, écriture non destructrice.
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class _GpsReading:
    """Relevé GPS d'un fichier : valeurs fusionnées, état, source, appareil.

    ``error`` invalide le relevé (``unknown``) ; ``warning`` n'invalide rien.
    """

    values: Mapping[str, Any]
    gps: GpsData | None
    state: GpsState
    source: str
    present: bool
    camera: str = ""
    error: str = ""
    warning: str = ""


def _failed_reading(message: str) -> _GpsReading:
    return _GpsReading(
        values={}, gps=None, state=GpsState.ABSENT, source="",
        present=False, error=message,
    )


def _gps_issue(reading: _GpsReading) -> str:
    """Raison de l'incomplétude, réserve sur la position ou cause d'échec.

    Vocabulaire fermé : ``unreadable``, ``null_island``, ``missing_latitude``,
    ``missing_longitude``, ``altitude_only``, ``unknown_sign``,
    ``unparseable`` (``""`` si absent ou valide).
    """
    if reading.error:
        return "unreadable"
    if not reading.present:
        return ""
    values = reading.values
    latitude = _num(values.get("GPSLatitude"))
    longitude = _num(values.get("GPSLongitude"))
    altitude = _num(values.get("GPSAltitude"))
    if latitude is None and longitude is None:
        return "altitude_only" if altitude is not None else "unparseable"
    if latitude is None:
        return "missing_latitude"
    if longitude is None:
        return "missing_longitude"
    if latitude == 0.0 and longitude == 0.0:
        return "null_island"
    if reading.state == GpsState.OK:
        if _is_missing(values.get("GPSLatitudeRef")) or _is_missing(values.get("GPSLongitudeRef")):
            return "unknown_sign"
        return ""
    return "unparseable"


def _read_gps_details(
    client: ExifToolClient,
    paths: Sequence[Path],
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, _GpsReading]:
    """Lit les métadonnées GPS par lots (clé = ``path.name``).

    Fusionne les familles selon ``EXIF > XMP > autres`` et recense les
    familles porteuses d'une balise de position.
    """
    result: dict[str, _GpsReading] = {}
    if not paths:
        return result
    payload = _read_json_in_batches(client, paths, _GPS_READ_ARGS, cancel_check=cancel_check)
    by_source = _index_by_source(payload)
    for path in paths:
        obj = by_source.get(os.path.normcase(os.path.normpath(str(path))))
        if obj is None:
            result[path.name] = _failed_reading("aucune réponse d'ExifTool pour ce fichier")
            continue
        by_family: dict[str, dict[str, Any]] = {}
        families_with_position: set[str] = set()
        makes: dict[str, str] = {}
        models: dict[str, str] = {}
        error = ""
        warning = ""
        for key, value in obj.items():
            group, name = _split_group(key)
            if name == "SourceFile":
                continue
            if name == "Error":
                if not error and not _is_missing(value):
                    error = _text(value)
                continue
            if name == "Warning":
                if not warning and not _is_missing(value):
                    warning = _text(value)
                continue
            if _is_missing(value):
                continue
            family = _family(group)
            if name == "Make":
                makes.setdefault(family, _text(value))
                continue
            if name == "Model":
                models.setdefault(family, _text(value))
                continue
            if not name.startswith("GPS"):
                continue
            by_family.setdefault(family, {})[name] = value
            if name in _POSITION_TAGS and family:
                families_with_position.add(family)
        merged: dict[str, Any] = {}
        for family in sorted(by_family):
            if family not in ("EXIF", "XMP"):
                merged.update(by_family[family])
        merged.update(by_family.get("XMP", {}))
        merged.update(by_family.get("EXIF", {}))
        gps, state = _parse_gps(merged)
        camera = camera_display_label(_preferred(makes), _preferred(models)) or ""
        result[path.name] = _GpsReading(
            values=merged, gps=gps, state=state,
            source="+".join(sorted(families_with_position)),
            present=bool(merged), camera=camera, error=error, warning=warning,
        )
    return result


def _gps_row(dataset: str, exported_at: str, path: Path, reading: _GpsReading) -> list[str]:
    """Formate une ligne d'export GPS (16 colonnes).

    Latitude/longitude à 7 décimales ; altitude et erreur à 2 décimales.
    """
    values = reading.values
    if reading.error:
        state = GPS_STATE_UNKNOWN
        latitude: float | None = None
        longitude: float | None = None
        altitude: float | None = None
    elif reading.gps is not None and reading.state == GpsState.OK:
        state = GPS_STATE_OK
        latitude = reading.gps.latitude
        longitude = reading.gps.longitude
        altitude = reading.gps.altitude_m
    elif reading.present:
        state = GPS_STATE_INCOMPLETE
        latitude = _num(values.get("GPSLatitude"))
        longitude = _num(values.get("GPSLongitude"))
        altitude = _num(values.get("GPSAltitude"))
    else:
        state = GPS_STATE_ABSENT
        latitude = None
        longitude = None
        altitude = None
    return [
        dataset,
        exported_at,
        path.name,
        reading.camera,
        state,
        _gps_issue(reading),
        _fmt(latitude, 7),
        _fmt(longitude, 7),
        _fmt(altitude, 2),
        _text(values.get("GPSAltitudeRef")),
        reading.source,
        _text(values.get("GPSDOP")),
        _fmt(_num(values.get("GPSHPositioningError")), 2),
        _text(values.get("GPSMeasureMode")),
        _text(values.get("GPSImgDirection")),
        _text(values.get("GPSImgDirectionRef")),
    ]


def _sanitize_for_filename(name: str) -> str:
    cleaned = "".join(
        ch if (ch not in _FORBIDDEN_CHARS and ord(ch) >= 32) else "_"
        for ch in name
    )
    cleaned = " ".join(cleaned.split()).strip().rstrip(". ")
    cleaned = cleaned[:100].strip().rstrip(". ")
    return cleaned or "dataset"


def _dataset_label(source: Path) -> str:
    if source.name:
        return source.name
    try:
        return source.resolve().name or "dataset"
    except OSError:
        return "dataset"


def _create_export_file(directory: Path, dataset: str, moment: datetime) -> tuple[Path, Any]:
    """Crée un CSV neuf (``utf-8-sig``, mode ``x``) sans jamais écraser.

    Ajoute un suffixe ``_2``..``_100`` en cas de collision et lève
    ``FileExistsError`` après 100 tentatives.
    """
    stem = (
        f"geolocalisation_{_sanitize_for_filename(dataset)}_"
        f"{moment.strftime('%Y-%m-%d_%Hh%Mm%Ss')}"
    )
    for attempt in range(1, _MAX_NAME_ATTEMPTS + 1):
        name = f"{stem}.csv" if attempt == 1 else f"{stem}_{attempt}.csv"
        path = directory / name
        try:
            handle = extended_path(path).open("x", encoding="utf-8-sig", newline="")
        except FileExistsError:
            continue
        return path, handle
    raise FileExistsError(
        f"Impossible de créer un nom d'export unique dans {directory.name} "
        f"après {_MAX_NAME_ATTEMPTS} essais."
    )


def _gps_read_candidates(source: Path) -> tuple[list[Path], list[tuple[Path, str]]]:
    """Trie les entrées de la racine en ``(candidates, excluded)``.

    Les dossiers sont ignorés ; liens symboliques, erreurs d'accès et
    extensions hors ``GPS_READ_EXTENSIONS`` sont consignés avec leur raison.
    """
    candidates: list[Path] = []
    excluded: list[tuple[Path, str]] = []
    for entry in sorted(extended_path(source).iterdir(), key=lambda p: p.name):
        try:
            info = os.lstat(entry)
        except FileNotFoundError:
            continue
        except OSError as exc:
            excluded.append((entry, f"accès impossible : {exc.strerror or exc}"))
            continue
        if stat.S_ISLNK(info.st_mode):
            excluded.append((entry, "lien symbolique ignoré"))
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        if entry.suffix.lower() in GPS_READ_EXTENSIONS:
            candidates.append(entry)
        else:
            excluded.append((
                entry,
                f"extension {entry.suffix or '(aucune)'} non prise en charge "
                "pour la lecture GPS",
            ))
    return candidates, excluded


def _log_perimeter(source: Path, config: Mapping[str, object]) -> None:
    """Journalise si l'export précède ou suit la préparation."""
    rejected_name = _rejected_dir_name(config)
    try:
        present = (source / rejected_name).is_dir()
    except OSError:
        present = False
    if present:
        LOGGER.info(
            "Export GPS : %s/ présent — périmètre du jeu préparé "
            "(photos conservées à la racine).", rejected_name,
        )
    else:
        LOGGER.info(
            "Export GPS : aucun %s/ — export avant préparation, "
            "le périmètre est la racine complète.", rejected_name,
        )


def export_gps(
    source: Path,
    config: Mapping[str, object],
    client: ExifToolClient,
    cancel_check: Callable[[], bool] | None = None,
    callbacks: ExifEditCallbacks | None = None,
) -> ExifEditSummary:
    """Sauvegarde les coordonnées GPS de la racine, sans modifier les images.

    Opération en lecture seule : les colonnes d'empreinte du journal restent
    vides. Une erreur ExifTool à la lecture ne lève pas et classe les
    candidats en ``unknown`` ; sans candidat ou sur annulation avant
    création du CSV, ``export_file`` vaut ``None`` (sinon un CSV partiel
    peut subsister après interruption).
    """
    source = Path(source)
    cancel = cancel_check or (lambda: False)
    prep_dir = _prep_dir(source, config)
    reports_dir = prep_dir / "reports"
    ensure_directory(prep_dir)
    mapping_file = _resolve_journal_path(prep_dir)
    dataset = _dataset_label(source)
    exported_at = _timestamp()

    _log_perimeter(source, config)
    candidates, excluded = _gps_read_candidates(source)
    all_paths = [path for path, _reason in excluded] + candidates
    rows: list[dict[str, str]] = []
    data_rows: list[list[str]] = []
    export_file: Path | None = None
    stopped = False
    global_error = ""
    undetermined = 0
    unreadable = 0
    any_present = False

    journal = _MappingJournal(mapping_file)
    journal.open()
    try:
        total = len(all_paths)
        done = 0

        def journalise(path: Path, result: str, error: str) -> None:
            row = {
                "timestamp": _timestamp(), "relative_path": path.name,
                "operation": "export_gps",
                "fingerprint_before": "", "fingerprint_after": "",
                "operation_result": result, "operation_error": error,
            }
            rows.append(row)
            journal.append(row)
            _emit(callbacks, "on_file_processed", path.name, result, error)

        for path, reason in excluded:
            journalise(path, RESULT_UNSUPPORTED, reason)
            done += 1
            _emit(callbacks, "on_progress", done, total, path.name)

        readings: dict[str, _GpsReading] = {}
        read_error = ""
        if candidates and not cancel():
            _emit(callbacks, "on_progress", done, total, "lecture des métadonnées GPS…")
            try:
                readings = _read_gps_details(client, candidates, cancel_check=cancel)
            except ExifToolTimeoutError as exc:
                read_error = f"timeout de lecture ExifTool : {exc}"
            except (ExifToolError, OSError) as exc:
                read_error = f"lecture ExifTool impossible : {exc}"
            if read_error:
                LOGGER.error("Export GPS — %s", read_error)
                _emit(callbacks, "on_error", read_error)
            elif cancel():
                stopped = True
                LOGGER.warning("Export GPS annulé pendant la lecture des métadonnées")

        if not stopped and cancel():
            stopped = True

        if not stopped:
            for path in candidates:
                if cancel():
                    stopped = True
                    LOGGER.warning("Export GPS annulé avant l'écriture du CSV")
                    break
                if read_error:
                    reading = _failed_reading(read_error)
                else:
                    reading = readings.get(path.name) or _failed_reading(
                        "aucune réponse d'ExifTool pour ce fichier"
                    )
                data_rows.append(_gps_row(dataset, exported_at, path, reading))
                if reading.error:
                    unreadable += 1
                    journalise(path, RESULT_IO, reading.error[:200])
                elif not reading.present:
                    journalise(path, RESULT_NO_GPS, reading.warning[:200])
                else:
                    any_present = True
                    if not reading.source:
                        undetermined += 1
                    journalise(path, RESULT_DONE, reading.warning[:200])
                done += 1
                _emit(callbacks, "on_progress", done, total, path.name)

        if undetermined:
            LOGGER.warning(
                "Export GPS : provenance EXIF/XMP indéterminée pour %d fichier(s) ; "
                "colonne gps_source laissée vide.", undetermined,
            )
        if unreadable:
            LOGGER.warning(
                "Export GPS : %d fichier(s) non lu(s), listés gps_state=unknown — "
                "leur géolocalisation est indéterminée, pas absente.", unreadable,
            )

        if data_rows and not stopped:
            if cancel():
                stopped = True
            else:
                ensure_directory(reports_dir)
                export_file, handle = _create_export_file(reports_dir, dataset, datetime.now())
                written_rows = 0
                try:
                    writer = csv.writer(handle, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
                    writer.writerow(GPS_EXPORT_COLUMNS)
                    for row in data_rows:
                        if cancel():
                            stopped = True
                            LOGGER.warning("Export GPS annulé pendant l'écriture du CSV")
                            break
                        writer.writerow(row)
                        written_rows += 1
                    handle.flush()
                    os.fsync(handle.fileno())
                finally:
                    handle.close()
                fsync_directory(reports_dir)
                LOGGER.info(
                    "Export GPS : %d ligne(s) écrites dans %s", written_rows, export_file.name
                )
    finally:
        journal.close()
        fsync_directory(prep_dir)

    if stopped:
        message = (
            "Export GPS interrompu : le CSV partiel reste exploitable."
            if export_file is not None
            else "Export GPS interrompu : aucun fichier n'a été créé."
        )
        _emit(callbacks, "on_error", message)
    elif export_file is None:
        global_error = "Export GPS : aucun fichier n'a été créé."
        _emit(callbacks, "on_error", global_error)
    elif not any_present:
        # État normal : un dataset sans GPS produit un CSV attestant
        # « absent » / « unknown ». Pas d'avertissement console, trace INFO
        # uniquement.
        LOGGER.info(
            "Export GPS : aucune coordonnée GPS exploitable ; le CSV atteste l'état "
            "(absent ou unknown) de chaque photographie."
        )

    return _summary(
        "export_gps",
        rows,
        export_file,
        journal.path,
        global_error=global_error,
        unprocessed_files=_unprocessed_files(all_paths, rows),
    )


# ---------------------------------------------------------------------------
# Suppressions.
# ---------------------------------------------------------------------------
def _fingerprint_before_write(path: Path, operation: str) -> str:
    """Empreinte partielle avant écriture (≤ 8 Ko), ou vide si indisponible.

    Constat d'audit, pas condition d'exécution : contrairement à la
    préparation, l'empreinte ne garde ici aucune fraîcheur — l'utilisateur a
    confirmé l'opération et la fraîcheur est portée par l'analyse obsolète.
    Une empreinte indisponible est donc journalisée, jamais inventée, et
    n'interdit pas l'écriture.
    """
    digest = compute_integrity_fingerprint(path)
    if digest is None:
        LOGGER.warning(
            "%s : empreinte partielle indisponible avant écriture pour %s — "
            "l'audit ne pourra pas attester l'état initial.", operation, path.name,
        )
        return ""
    return digest


def _fingerprint_after_write(path: Path, operation: str) -> str:
    """Empreinte partielle après écriture, calculée quel que soit le résultat.

    Un échec peut survenir après une écriture partielle : c'est précisément
    le cas où l'état final compte. Retourne ``""`` avec avertissement si
    l'empreinte est indisponible.
    """
    digest = compute_integrity_fingerprint(path)
    if digest is None:
        LOGGER.warning(
            "%s : empreinte partielle indisponible après écriture pour %s — "
            "l'état final du fichier n'est pas attesté.", operation, path.name,
        )
        return ""
    return digest


def _strip_operation(
    source: Path,
    config: Mapping[str, object],
    client: ExifToolClient,
    operation: str,
    extensions: frozenset[str],
    write_args: Sequence[str],
    cancel_check: Callable[[], bool] | None,
    callbacks: ExifEditCallbacks | None,
) -> ExifEditSummary:
    """Cœur commun de strip_gps et strip_all : -stay_open, traçabilité.

    Un seul passage d'écriture par fichier, puis une relecture de contrôle.
    La lecture préalable (présence GPS, ou présence du profil ICC) est faite
    APRÈS le démarrage de la session et dans le bloc protégé : ExifTool absent
    produit le même comportement pour les deux opérations. Une erreur ou une
    omission par fichier produit ``failed_io`` sans écriture ; les autres
    fichiers continuent.
    """
    source = Path(source)
    cancel = cancel_check or (lambda: False)
    prep_dir = _prep_dir(source, config)
    ensure_directory(prep_dir)
    mapping_file = _resolve_journal_path(prep_dir)
    supported, unsupported = _write_supported_files(source, extensions)
    all_paths = [*unsupported, *supported]
    rows: list[dict[str, str]] = []
    gps_tags_by_file: dict[str, tuple[str, ...]] = {}
    icc_by_file: dict[str, bool] = {}
    pre_read_errors: dict[str, str] = {}
    journal = _MappingJournal(mapping_file)
    journal.open()
    session: _StayOpenSession | None = None
    if operation == "strip_gps":
        verify = _verify_gps_removal
        residual_result = RESULT_RESIDUAL_GPS
    else:
        verify = _verify_metadata_removal
        residual_result = RESULT_OTHER
    stopped = False
    global_error = ""
    try:
        session = _StayOpenSession(client, cancel)
        if not session.start():
            global_error = "ExifTool indisponible : opération annulée"
            _emit(callbacks, "on_error", global_error)
            return _summary(
                operation,
                rows,
                None,
                journal.path,
                global_error=global_error,
                unprocessed_files=_unprocessed_files(all_paths, rows),
            )
        try:
            if operation == "strip_gps":
                gps_tags_by_file, pre_read_errors = _read_gps_presence(
                    client, supported, cancel_check=cancel
                )
            else:
                icc_by_file, pre_read_errors = _read_icc_presence(
                    client, supported, cancel_check=cancel
                )
        except (ExifToolError, ExifToolTimeoutError, OSError) as exc:
            message = f"Lecture préalable impossible : {exc}"
            LOGGER.error("%s — %s", operation, message)
            _emit(callbacks, "on_error", message)
            return _summary(
                operation,
                rows,
                None,
                journal.path,
                global_error=message,
                unprocessed_files=_unprocessed_files(all_paths, rows),
            )
        if cancel():
            stopped = True
            LOGGER.warning("%s annulée avant le début des écritures", operation)
        if not stopped:
            total = len(supported) + len(unsupported)
            done = 0
            for path in unsupported:
                row = {
                    "timestamp": _timestamp(), "relative_path": path.name,
                    "operation": operation,
                    "fingerprint_before": "", "fingerprint_after": "",
                    "operation_result": RESULT_UNSUPPORTED,
                    "operation_error": "format non supporté en écriture",
                }
                rows.append(row)
                journal.append(row)
                _emit(callbacks, "on_file_processed", path.name, RESULT_UNSUPPORTED, row["operation_error"])
                done += 1
                _emit(callbacks, "on_progress", done, total, path.name)
            for path in supported:
                if cancel():
                    stopped = True
                    LOGGER.warning("%s annulée entre deux fichiers", operation)
                    break
                gps_tags = (
                    gps_tags_by_file.get(path.name)
                    if operation == "strip_gps"
                    else None
                )
                icc_before = (
                    icc_by_file.get(path.name)
                    if operation == "strip_all"
                    else None
                )
                pre_read_error = pre_read_errors.get(path.name)
                if pre_read_error is None:
                    if operation == "strip_gps" and gps_tags is None:
                        pre_read_error = "état GPS indéterminé"
                    elif operation == "strip_all" and icc_before is None:
                        pre_read_error = "état ICC indéterminé"
                if pre_read_error is not None:
                    error = f"lecture préalable impossible : {pre_read_error}"[:200]
                    row = {
                        "timestamp": _timestamp(), "relative_path": path.name,
                        "operation": operation,
                        "fingerprint_before": "", "fingerprint_after": "",
                        "operation_result": RESULT_IO, "operation_error": error,
                    }
                    rows.append(row)
                    journal.append(row)
                    _emit(callbacks, "on_file_processed", path.name, RESULT_IO, error)
                    _emit(callbacks, "on_error", f"{path.name} : {error}")
                    done += 1
                    _emit(callbacks, "on_progress", done, total, path.name)
                    continue
                if operation == "strip_gps" and not gps_tags:
                    row = {
                        "timestamp": _timestamp(), "relative_path": path.name,
                        "operation": operation,
                        "fingerprint_before": "", "fingerprint_after": "",
                        "operation_result": RESULT_NO_GPS, "operation_error": "",
                    }
                    rows.append(row)
                    journal.append(row)
                    _emit(callbacks, "on_file_processed", path.name, RESULT_NO_GPS, "")
                    done += 1
                    _emit(callbacks, "on_progress", done, total, path.name)
                    continue
                before = _fingerprint_before_write(path, operation)
                result, error = RESULT_DONE, ""
                try:
                    result, error = _write_and_verify(
                        session, client, path, write_args, verify, residual_result,
                        icc_before=icc_before,
                    )
                except ExifToolTimeoutError:
                    after = _fingerprint_after_write(path, operation)
                    row = {
                        "timestamp": _timestamp(), "relative_path": path.name,
                        "operation": operation,
                        "fingerprint_before": before, "fingerprint_after": after,
                        "operation_result": RESULT_IO, "operation_error": "exiftool_timeout",
                    }
                    rows.append(row)
                    journal.append(row)
                    _emit(callbacks, "on_file_processed", path.name, RESULT_IO, "exiftool_timeout")
                    _emit(callbacks, "on_error", f"Timeout d'écriture ExifTool sur {path.name}")
                    done += 1
                    _emit(callbacks, "on_progress", done, total, path.name)
                    if cancel():
                        stopped = True
                        break
                    if not session.restart_after_timeout():
                        global_error = (
                            "ExifTool n'a pas pu être relancé après un timeout ; "
                            "opération interrompue."
                        )
                        stopped = True
                        break
                    continue
                after = _fingerprint_after_write(path, operation)
                if result.startswith("failed_") and before and after and before != after:
                    LOGGER.warning(
                        "%s : %s a été modifié malgré l'échec signalé (%s) — "
                        "l'analyse doit être relancée.", operation, path.name, result,
                    )
                row = {
                    "timestamp": _timestamp(), "relative_path": path.name,
                    "operation": operation,
                    "fingerprint_before": before, "fingerprint_after": after,
                    "operation_result": result, "operation_error": error,
                }
                rows.append(row)
                journal.append(row)
                _emit(callbacks, "on_file_processed", path.name, result, error)
                if result.startswith("failed_"):
                    _emit(callbacks, "on_error", f"{path.name} : {error or result}")
                done += 1
                _emit(callbacks, "on_progress", done, total, path.name)
                if result == RESULT_OTHER and not session.is_running:
                    if cancel():
                        stopped = True
                        break
                    if not session.ensure_alive_or_restart():
                        global_error = (
                            "ExifTool s'est arrêté et n'a pas pu être relancé ; "
                            "opération interrompue."
                        )
                        stopped = True
                        break
    finally:
        try:
            if session is not None:
                session.close()
        finally:
            try:
                journal.close()
            finally:
                fsync_directory(prep_dir)
    if stopped:
        _emit(callbacks, "on_error", f"{operation} interrompue : le CSV de traçabilité reste exploitable.")
    residual = sum(1 for r in rows if r["operation_result"] == RESULT_RESIDUAL_GPS)
    if residual:
        LOGGER.warning(
            "%s : %d fichier(s) conservent des données de localisation après écriture "
            "(operation_result=failed_residual_gps dans le journal).", operation, residual,
        )
    icc_lost = sum(1 for r in rows if r["operation_result"] == RESULT_ICC_LOST)
    if icc_lost:
        LOGGER.warning(
            "%s : %d fichier(s) ont perdu leur profil ICC — pixels intacts, rendu "
            "potentiellement modifié (operation_result=failed_icc_lost).", operation, icc_lost,
        )
    return _summary(
        operation,
        rows,
        None,
        journal.path,
        global_error=global_error,
        unprocessed_files=_unprocessed_files(all_paths, rows),
    )


def strip_gps(
    source: Path,
    config: Mapping[str, object],
    client: ExifToolClient,
    cancel_check: Callable[[], bool] | None = None,
    callbacks: ExifEditCallbacks | None = None,
) -> ExifEditSummary:
    """Supprime toute donnée de localisation des photos supportées.

    Périmètre : IFD GPS EXIF, tous les tags GPS de XMP-exif, coordonnées et
    altitudes du XMP drone. Les MakerNotes sont détectées et signalées, jamais
    réécrites. Les autres tags (appareil, date, exposition) sont préservés.
    """
    return _strip_operation(
        source, config, client, "strip_gps", GPS_WRITE_EXTENSIONS,
        write_args=_GPS_DELETE_ARGS,
        cancel_check=cancel_check, callbacks=callbacks,
    )


def strip_all(
    source: Path,
    config: Mapping[str, object],
    client: ExifToolClient,
    cancel_check: Callable[[], bool] | None = None,
    callbacks: ExifEditCallbacks | None = None,
) -> ExifEditSummary:
    """Supprime toutes les métadonnées descriptives des JPEG.

    EXIF, XMP, IPTC, Photoshop, MakerNotes, commentaires et vignettes
    intégrées. Le profil ICC est préservé via `--ICC_Profile:all` et sa
    présence vérifiée avant/après.
    Les TIFF restent `skipped_unsupported` : leur structure vit dans leurs IFD.

    L'appelant DOIT avoir exigé la saisie du mot « SUPPRIMER » (espaces de bord
    ignorés) et annoncé les deux conséquences en cascade : le tag Orientation
    disparaît et la date disparaît (après réanalyse, le renommage devient
    alphabétique).
    Aucune trace du contenu retiré n'est conservée.
    """
    return _strip_operation(
        source, config, client, "strip_all", STRIP_ALL_EXTENSIONS,
        write_args=_METADATA_DELETE_ARGS,
        cancel_check=cancel_check, callbacks=callbacks,
    )


# ---------------------------------------------------------------------------
# Relecture des CSV.
# ---------------------------------------------------------------------------
def read_gps_csv(path: Path) -> dict[str, dict[str, str]]:
    """Lit un document de géolocalisation indexé par ``relative_path``.

    Exclut ``absent``, ``unknown`` et les lignes sans ``relative_path`` ;
    ``incomplete`` reste inclus, donc filtrer sur ``gps_state == "ok"``
    pour une réinjection.
    """
    rows = read_mapping_csv(path)
    return {
        row["relative_path"]: row
        for row in rows
        if row.get("relative_path")
        and row.get("gps_state") not in _NON_REINJECTABLE_STATES
    }


def read_mapping_csv(path: Path) -> list[dict[str, str]]:
    """Relit un CSV du module (export GPS ou journal, l'un ou l'autre schéma).

    Lecture par nom de colonne : les journaux historiques (`sha256_*`) et
    courants (`fingerprint_*`) sont tous deux lisibles sans conversion.
    """
    with extended_path(Path(path)).open("r", encoding="utf-8-sig", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


def _has_data_rows(path: Path) -> bool:
    """Vrai si le CSV contient une ligne exploitable (ou sans ``gps_state``).

    Exclut ``absent``, ``unknown`` et ``""`` ; ``incomplete`` compte comme
    donnée. Retourne ``False`` si le fichier est illisible ou invalide.
    """
    try:
        with extended_path(Path(path)).open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                state = row.get("gps_state")
                if state is None:
                    return True
                if state and state not in _NON_REINJECTABLE_STATES:
                    return True
    except (OSError, UnicodeDecodeError, csv.Error):
        return False
    return False


def _safe_mtime_ns(path: Path) -> int | None:
    path = extended_path(Path(path))
    try:
        if not path.is_file():
            return None
        return path.stat().st_mtime_ns
    except OSError:
        return None


def has_existing_gps_export(source: Path, config: Mapping[str, object]) -> Path | None:
    """Retourne l'export GPS exploitable le plus récent, ou ``None``.

    Explore ``<prep_dir>``, ``<source>/<basename(prep_dir)>_*`` et leurs
    sous-dossiers ``reports/`` pour ``geolocalisation_*.csv`` et
    ``exif_gps*.csv`` (sélection par ``st_mtime_ns``).
    """
    source = Path(source)
    prep_dir = _prep_dir(source, config)
    roots = [prep_dir]
    try:
        roots.extend(sorted(extended_path(source).glob(prep_dir.name + "_*")))
    except OSError:
        pass
    candidates: list[Path] = []
    for root in roots:
        for folder in (root, root / "reports"):
            try:
                folder_io = extended_path(folder)
                if not folder_io.is_dir():
                    continue
                for pattern in ("geolocalisation_*.csv", "exif_gps*.csv"):
                    candidates.extend(folder_io.glob(pattern))
            except OSError:
                continue
    dated: list[tuple[int, Path]] = []
    for path in candidates:
        mtime = _safe_mtime_ns(path)
        if mtime is not None and _has_data_rows(path):
            dated.append((mtime, path))
    if not dated:
        return None
    return max(dated, key=lambda item: item[0])[1]