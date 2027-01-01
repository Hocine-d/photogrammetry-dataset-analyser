"""Préparation du dataset : plan, précontrôle, exécution, journal, reprise.

Flux (espace 3 « Appliquer les rejets et renommer ») : ``precheck()`` dans
``PreparationPrecheckWorker`` → choix de l'utilisateur (Reprendre / Archiver
et recommencer / Annuler) → ``build_plan()`` (aperçu et confirmation, thread
UI) → ``execute()`` ou ``resume()`` dans le PreparationWorker.

Invariants clés :
- ``preparation_plan.json`` est publié atomiquement par lien dur exclusif et
  ``preparation_manifest.json`` par remplacement atomique (fichier temporaire +
  ``flush()`` + ``os.fsync()`` + ``os.replace()`` + ``fsync_directory()``) ;
- ``preparation_plan.json`` est écrit **avant** la première opération de
  fichier ;
- ``rename_mapping.csv`` est écrit ligne par ligne, chaque ligne flushée et
  synchronisée après la synchronisation des dossiers parents de chaque
  renommage réussi ;
- aucune destination n'est jamais écrasée ; les collisions sont détectées dans
  l'aperçu et la préparation ne démarre pas tant qu'il en reste ;
- exécution initiale et reprise vérifient avant déplacement la taille,
  ``st_mtime_ns`` et l'empreinte partielle (plus SHA-256 complet en mode
  ``full``), avec le mode d'intégrité du plan ;
- la reprise applique le mode d'intégrité figé dans le plan, jamais celui de la
  configuration courante ;
- ``execute()`` n'écrase pas un plan ou un journal existants : publication du
  plan par lien dur exclusif et création du CSV en mode ``x`` ;
- préparation, archivage et reprise partagent un verrou OS non bloquant hors
  du dataset ; le worker conserve le même verrou entre archivage et exécution ;
- plans, artefacts, sources et destinations sont confinés et inspectés par
  ``lstat`` lors de l'exécution et de la reprise : aucun lien
  symbolique/reparse point n'y est suivi (la lecture de lisibilité de
  ``rename_mapping.csv`` par ``precheck()`` passe par ``is_file()``/``open()``
  sans ``lstat``) ;
- le journal tolère une dernière ligne tronquée (y compris en plein caractère
  UTF-8 multi-octets ou sur un en-tête partiel) et refuse toute autre ligne mal
  formée : les erreurs de lecture deviennent des ``PreparationRefusedError`` ;
- le résumé d'une exécution annulée porte ``is_cancelled`` : il n'est jamais
  « réussi ».
"""

from __future__ import annotations

import csv
import hashlib
import heapq
import json
import logging
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any, TextIO

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

from core.exceptions import PreparationRefusedError, RenamingConflictError
from core.models import (
    DatasetReport,
    PhotoRecord,
    PreparationOperation,
    PreparationPrecheck,
    PreparationSummary,
    ReadResult,
)
from core.parallelism import map_bounded_ordered, resolve_worker_plan
from core.paths import validate_dataset_name
from readers.file_fingerprint import (
    FINGERPRINT_ALGORITHM,
    compute_integrity_fingerprint,
    compute_sha256_full,
    fsync_directory,
    identity_matches,
)
from services import file_operations
from services.file_operations import (
    FileOperationError,
    ensure_directory,
    move_or_rename,
)

if TYPE_CHECKING:
    from _csv import Writer

    from core.decisions import DecisionSnapshot

LOGGER = logging.getLogger(__name__)

PLAN_SCHEMA_VERSION = 1
MANIFEST_SCHEMA_VERSION = 1
PLAN_FILENAME = "preparation_plan.json"
MAPPING_FILENAME = "rename_mapping.csv"
MANIFEST_FILENAME = "preparation_manifest.json"

CSV_COLUMNS: tuple[str, ...] = (
    "timestamp", "status", "source_relative_path", "source_name", "source_size_bytes",
    "source_mtime_ns", "source_integrity_fingerprint", "source_quick_hash",
    "source_sha256_full", "destination_relative_path", "destination_name",
    "operation_result", "operation_error",
)
_EXPECTED_HEADER_BYTES = ("\ufeff" + ",".join(CSV_COLUMNS) + "\r\n").encode("utf-8")

#: Noms réservés Windows.
_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

#: Seuil d'espace libre (avertissement seulement, sans blocage).
MIN_FREE_SPACE_BYTES = 100 * 1024 * 1024

#: Modes d'intégrité, codes de statut et issues de précontrôle valides.
_INTEGRITY_MODES = ("partial", "full")
_STATUS_CODES = ("Accepted", "Rejected", "Unreadable")
_VALID_PREFLIGHT_RESULTS = frozenset({
    "ready",
    "failed_io",
    "skipped_source_changed",
    "skipped_integrity_unavailable",
})

#: Taille de bloc pour relire la fin d'un journal sans charger tout le fichier.
_TAIL_READ_CHUNK_BYTES = 64 * 1024

#: Vocabulaire fermé des résultats d'opération inscrits dans le journal CSV.
_VALID_OPERATION_RESULTS = frozenset({
    "renamed",
    "moved",
    "failed_io",
    "failed_permission",
    "failed_other",
    "skipped_already_done",
    "skipped_collision",
    "skipped_source_missing",
    "skipped_source_changed",
    "skipped_integrity_unavailable",
    "skipped_destination_mismatch",
})


def sanitize_dataset_name(name: str) -> str:
    """Valide et assainit un nom de dataset selon les contraintes Windows.

    Retire les blancs initiaux ainsi que les points et blancs finaux avant de
    retourner le nom nettoyé, puis délègue au validateur partagé
    ``core.paths.validate_dataset_name()`` (qui refuse notamment un tiret
    initial). Lève :class:`PreparationRefusedError` si le nom est invalide.
    """
    if not isinstance(name, str):
        raise PreparationRefusedError("Nom de dataset invalide.")
    cleaned = name.strip()
    while cleaned.endswith((".", " ")):
        cleaned = cleaned[:-1].rstrip()
    try:
        return validate_dataset_name(cleaned)
    except ValueError as exc:
        raise PreparationRefusedError(str(exc)) from exc


def _now() -> datetime:
    return datetime.now().astimezone()


def _timestamp_str(dt: datetime | None = None) -> str:
    return (dt or _now()).isoformat(timespec="seconds")


def _parse_timestamp(value: Any) -> datetime:
    """Relit un horodatage ISO 8601 du plan ; à défaut, l'instant courant."""
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return _now()


def _ext(path: Path) -> Path:
    """Applique le préfixe long-path Windows via ``services.file_operations``."""
    return file_operations.extended_path(path)


def _path_lexists(path: Path) -> bool:
    return os.path.lexists(_ext(path))


def _fsync_rename_parents(source_path: Path, destination_path: Path) -> None:
    """Synchronise les dossiers parents après un renommage réussi."""
    source_parent = _ext(source_path.parent)
    destination_parent = _ext(destination_path.parent)
    fsync_directory(source_parent)
    if os.path.normcase(os.path.normpath(str(destination_parent))) != os.path.normcase(
        os.path.normpath(str(source_parent))
    ):
        fsync_directory(destination_parent)


def _lock_base_dir() -> Path:
    """Dossier utilisateur des verrous, hors des artefacts du dataset."""
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        base = Path(os.environ["LOCALAPPDATA"])
    else:
        base = Path.home() / ".local" / "state"
    return base / "PhotogrammetryAnalyser" / "locks"


def _dataset_lock_path(source: Path) -> Path:
    """Chemin persistant du verrou, unique au chemin canonique du dataset."""
    try:
        canonical_source = source.resolve()
        lock_root = _lock_base_dir().resolve()
    except (OSError, RuntimeError) as exc:
        raise PreparationRefusedError(
            f"Impossible de déterminer le verrou interprocessus du dataset : {exc}"
        ) from exc
    digest = hashlib.sha256(
        os.path.normcase(str(canonical_source)).encode("utf-8")
    ).hexdigest()
    try:
        lock_path = (lock_root / f"{digest}.lock").resolve()
    except (OSError, RuntimeError) as exc:
        raise PreparationRefusedError(
            f"Impossible de déterminer le verrou interprocessus du dataset : {exc}"
        ) from exc
    try:
        lock_path.relative_to(canonical_source)
    except ValueError:
        return lock_path
    raise PreparationRefusedError(
        f"Emplacement du verrou interprocessus refusé dans le dataset : {lock_path}"
    )


class _DatasetOperationLock:
    """Verrou OS non bloquant sur un octet persistant, libéré à la fermeture."""

    def __init__(self, source: Path) -> None:
        self.path = _dataset_lock_path(source)
        self._fd: int | None = None

    def acquire(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise PreparationRefusedError(
                f"Impossible d'ouvrir le verrou interprocessus {self.path} : {exc}"
            ) from exc
        try:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            if sys.platform == "win32":
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException as exc:
            try:
                os.close(fd)
            except OSError:
                pass
            if isinstance(exc, OSError):
                raise PreparationRefusedError(
                    "Une autre opération de préparation est déjà en cours pour ce "
                    f"dataset, ou son verrou est indisponible ({self.path}) : {exc}"
                ) from exc
            raise
        self._fd = fd

    def release(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            if sys.platform == "win32":
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError as exc:
            LOGGER.warning("Libération explicite du verrou %s impossible : %s", self.path, exc)
        finally:
            try:
                os.close(fd)
            except OSError as exc:
                LOGGER.warning("Fermeture du verrou %s impossible : %s", self.path, exc)


def _write_text_durable(path: Path, text: str, *, exclusive: bool = False) -> None:
    """Écrit en UTF-8, avec remplacement ou création exclusive puis synchronisation."""
    target = _ext(path)
    ensure_directory(path.parent)
    parent = _ext(path.parent)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    fh = None
    try:
        fh = os.fdopen(fd, "w", encoding="utf-8")
        with fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if exclusive:
            os.link(tmp_path, target)
        else:
            os.replace(tmp_path, target)
    except BaseException:
        if fh is None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    if exclusive:
        try:
            tmp_path.unlink()
        except OSError as exc:
            LOGGER.warning("Fichier temporaire %s non supprimé : %s", tmp_path, exc)
    fsync_directory(parent)


def _jsonable(value: Any) -> Any:
    """Convertit récursivement mappings, séquences, ensembles et ``Path``.

    Nécessaire pour la configuration gelée (``MappingProxyType``, tuples) ;
    les clés de mapping sont converties en ``str``.
    """
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    return value


def _require_int_setting(value: Any, key: str, *, minimum: int) -> int:
    if isinstance(value, bool):
        raise PreparationRefusedError(
            f"preparation.{key} doit être un entier >= {minimum} (reçu {value!r})."
        )
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise PreparationRefusedError(
            f"preparation.{key} doit être un entier >= {minimum} (reçu {value!r})."
        ) from exc
    if parsed < minimum:
        raise PreparationRefusedError(
            f"preparation.{key} doit être >= {minimum} (reçu {parsed})."
        )
    return parsed


# ---------------------------------------------------------------------------
# Journal CSV ligne par ligne.
# ---------------------------------------------------------------------------


class JournalCSV:
    """Journal CSV synchronisé (``flush`` + ``os.fsync``) par ligne."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._fh: TextIO | None = None
        self._writer: Writer | None = None

    def __enter__(self) -> JournalCSV:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close(suppress_sync_error=exc_type is not None)

    def create(self) -> None:
        """Crée un nouveau journal en mode exclusif, avec en-tête synchronisé."""
        self._open_with_header("x")

    def _rewrite_with_header(self) -> None:
        """Répare un journal vide ou à l'en-tête tronqué pendant une reprise."""
        self._open_with_header("w")

    def _open_with_header(self, mode: str) -> None:
        ensure_directory(self._path.parent)
        target = _ext(self._path)
        if mode == "x":
            fh = target.open("x", encoding="utf-8-sig", newline="")
        else:
            fh = target.open("w", encoding="utf-8-sig", newline="")
        try:
            writer = csv.writer(fh, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
            writer.writerow(CSV_COLUMNS)
            fh.flush()
            os.fsync(fh.fileno())
        except BaseException:
            fh.close()
            raise
        self._fh = fh
        self._writer = writer
        fsync_directory(_ext(self._path.parent))

    def open_for_append(self) -> None:
        """Ouvre le journal en ajout (sans BOM) ou le crée s'il manque.

        Une dernière ligne sans fin de ligne est retirée avant ajout afin que
        la suivante ne s'y colle pas (réconciliée à la reprise). Un fichier
        vide ou à l'en-tête tronqué est recréé avec l'en-tête.
        """
        target = _ext(self._path)
        if not target.exists():
            self.create()
            return
        if target.stat().st_size == 0:
            self._rewrite_with_header()
            return
        if not self._discard_torn_tail():
            # En-tête tronqué : le journal a déjà été recréé et ouvert.
            return
        fh = target.open("a", encoding="utf-8", newline="")
        self._fh = fh
        self._writer = csv.writer(fh, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")

    def _discard_torn_tail(self) -> bool:
        """Retire une dernière ligne sans fin de ligne.

        Ne lit que la fin binaire du journal par blocs, sans charger tout le
        fichier. Retourne ``True`` si le journal est prêt pour l'ajout,
        ``False`` si l'en-tête était incomplet et que le fichier a été recréé
        et ouvert (il ne contenait alors aucune opération).
        """
        target = _ext(self._path)
        newline_pos = -1
        size = 0
        with target.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size > 0:
                fh.seek(size - 1)
                if fh.read(1) == b"\n":
                    return True
            end = size
            while end > 0:
                start = max(0, end - _TAIL_READ_CHUNK_BYTES)
                fh.seek(start)
                chunk = fh.read(end - start)
                offset = chunk.rfind(b"\n")
                if offset != -1:
                    newline_pos = start + offset
                    break
                end = start
        if newline_pos == -1:
            LOGGER.warning("Journal %s : en-tête tronqué, journal recréé.", self._path)
            self._rewrite_with_header()
            return False
        LOGGER.warning(
            "Journal %s : dernière ligne tronquée retirée (%d octet(s)).",
            self._path, size - (newline_pos + 1),
        )
        with target.open("rb+") as fh:
            fh.truncate(newline_pos + 1)
            fh.flush()
            os.fsync(fh.fileno())
        return True

    def append(self, row: Mapping[str, Any]) -> None:
        """Écrit une ligne puis la synchronise sur disque."""
        if self._writer is None:
            raise RuntimeError("JournalCSV non ouvert.")
        self._writer.writerow([row.get(column, "") for column in CSV_COLUMNS])
        self._sync()

    def _sync(self) -> None:
        if self._fh is None:
            raise RuntimeError("JournalCSV non ouvert.")
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def close(self, *, suppress_sync_error: bool = False) -> None:
        fh = self._fh
        self._fh = None
        self._writer = None
        if fh is None:
            return
        try:
            try:
                fh.flush()
                os.fsync(fh.fileno())
            except OSError as exc:
                if not suppress_sync_error:
                    raise
                LOGGER.warning(
                    "Erreur de synchronisation à la fermeture du journal %s : %s",
                    self._path, exc,
                )
        finally:
            fh.close()


def _parse_mapping(
    path: Path, *, collect_rows: bool = True
) -> tuple[list[str] | None, list[dict[str, str]]]:
    """Lit ``rename_mapping.csv`` en flux : retourne ``(en-tête, lignes)``.

    Retourne ``(None, [])`` si le fichier est vide ou réduit à un préfixe
    d'en-tête interrompu. Lève :class:`PreparationRefusedError` si le fichier
    est illisible (E/S, encodage, CSV invalide), si l'en-tête ne correspond
    pas exactement à ``CSV_COLUMNS`` ou si une ligne a un nombre de champs
    incorrect. Une dernière ligne sans fin de ligne est écartée au niveau octet
    avant décodage UTF-8 afin de tolérer une coupure en plein caractère
    multi-octets. Le CSV est parsé en mode strict, ligne par ligne ; avec
    ``collect_rows=False``, les lignes sont validées sans être conservées.
    """

    def decode_line(raw: bytes, *, first: bool) -> str:
        try:
            return raw.decode("utf-8-sig" if first else "utf-8")
        except UnicodeError as exc:
            raise PreparationRefusedError(f"rename_mapping.csv illisible : {exc}") from exc

    rows: list[dict[str, str]] = []
    fieldnames: list[str] | None = None
    try:
        with _ext(path).open("rb") as fh:
            first_line = fh.readline()
            if not first_line:
                return None, []
            if (
                not first_line.endswith(b"\n")
                and len(first_line) < len(_EXPECTED_HEADER_BYTES)
                and _EXPECTED_HEADER_BYTES.startswith(first_line)
            ):
                LOGGER.warning(
                    "rename_mapping.csv : en-tête tronqué ignoré (écriture interrompue)."
                )
                return None, []
            first_text = decode_line(first_line, first=True)

            def line_iter() -> Iterator[str]:
                yield first_text
                for raw_line in fh:
                    if not raw_line.endswith(b"\n"):
                        LOGGER.warning(
                            "rename_mapping.csv : dernière ligne incomplète ignorée "
                            "(écriture interrompue)."
                        )
                        break
                    yield decode_line(raw_line, first=False)

            reader = csv.DictReader(line_iter(), strict=True)
            try:
                raw_fieldnames = reader.fieldnames
                if raw_fieldnames is None:
                    return None, []
                fieldnames = list(raw_fieldnames)
                if tuple(fieldnames) != CSV_COLUMNS:
                    raise PreparationRefusedError(
                        "rename_mapping.csv : en-tête inattendu (colonnes ou ordre non conformes)."
                    )
                for index, raw in enumerate(reader):
                    if None in raw or any(value is None for value in raw.values()):
                        raise PreparationRefusedError(
                            f"rename_mapping.csv : ligne {index + 2} mal formée "
                            "(nombre de champs incorrect)."
                        )
                    if collect_rows:
                        rows.append(dict(raw))
            except csv.Error as exc:
                raise PreparationRefusedError(
                    f"rename_mapping.csv illisible : {exc}"
                ) from exc
    except OSError as exc:
        raise PreparationRefusedError(f"rename_mapping.csv illisible : {exc}") from exc
    if fieldnames is None:
        return None, []
    return list(fieldnames), rows


def read_mapping_rows(path: Path) -> list[dict[str, str]]:
    """Relit les lignes d'un ``rename_mapping.csv`` existant, dans l'ordre.

    Retourne ``[]`` si le fichier est absent, vide ou limité à l'en-tête ;
    lève :class:`PreparationRefusedError` s'il est illisible ou non conforme.
    """
    if not _ext(path).is_file():
        return []
    return _parse_mapping(path)[1]


# ---------------------------------------------------------------------------
# Plan de préparation.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PlannedOperation:
    """Opération prévue par le plan, avec son résultat de précontrôle."""

    status: str  # Accepted | Rejected | Unreadable
    source_relative_path: str
    source_name: str
    source_size_bytes: int
    source_mtime_ns: int
    source_integrity_fingerprint: str | None
    source_quick_hash: str | None
    source_sha256_full: str | None
    destination_relative_path: str | None
    #: ready | failed_io | skipped_source_changed |
    #: skipped_integrity_unavailable
    preflight_result: str
    preflight_error: str | None
    #: Vrai quand la destination est le fichier source lui-même.
    already_done: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "source_relative_path": self.source_relative_path,
            "source_size_bytes": self.source_size_bytes,
            "source_mtime_ns": self.source_mtime_ns,
            "source_integrity_fingerprint": self.source_integrity_fingerprint,
            "source_sha256_full": self.source_sha256_full,
            "preflight_result": self.preflight_result,
            "preflight_error": self.preflight_error,
            "destination_relative_path": self.destination_relative_path,
        }


@dataclass(frozen=True, slots=True)
class PreparationPlan:
    """Plan figé, écrit avant la première opération de fichier."""

    dataset_name: str
    integrity_mode: str
    created_at: datetime
    operations: tuple[PlannedOperation, ...]
    source_path: Path

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": PLAN_SCHEMA_VERSION,
            "created_at": _timestamp_str(self.created_at),
            "dataset_name": self.dataset_name,
            "source_path": str(self.source_path),
            "integrity_mode": self.integrity_mode,
            "integrity_fingerprint_algorithm": FINGERPRINT_ALGORITHM,
            "operations": [op.to_json() for op in self.operations],
        }


@dataclass
class PreparationCallbacks:
    """Rappels de progression (adaptés en signaux par le Worker)."""

    on_progress: Callable[[int, int, str], None] | None = None
    on_file_processed: Callable[[str, str, str], None] | None = None
    on_error: Callable[[str], None] | None = None


def _emit_progress(
    callbacks: PreparationCallbacks | None, done: int, total: int, label: str
) -> None:
    if callbacks is not None and callbacks.on_progress is not None:
        callbacks.on_progress(done, total, label)


def _emit_file_processed(
    callbacks: PreparationCallbacks | None, rel_path: str, result: str, error: str
) -> None:
    if callbacks is not None and callbacks.on_file_processed is not None:
        callbacks.on_file_processed(rel_path, result, error)


def _emit_error(callbacks: PreparationCallbacks | None, message: str) -> None:
    if callbacks is not None and callbacks.on_error is not None:
        callbacks.on_error(message)


def _checked_relative_path(value: Any) -> str:
    """Valide un chemin relatif du plan et le retourne tel quel.

    Lève ``ValueError`` si ``value`` n'est pas une chaîne non vide, contient
    des caractères de contrôle ou ``:``, est absolu, contient un segment vide,
    ``.`` ou ``..``, ou comporte un segment réservé sous Windows.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"chemin invalide : {value!r}")
    if any(ord(char) < 32 or char == ":" for char in value):
        raise ValueError(f"caractère interdit ou de contrôle dans le chemin : {value!r}")
    normalized = value.replace("\\", "/")
    anchor = PureWindowsPath(normalized)
    if anchor.drive or anchor.root:
        raise ValueError(f"chemin absolu interdit : {value!r}")
    parts = normalized.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"chemin non relatif au dossier source : {value!r}")
    for part in parts:
        if part.split(".")[0].rstrip().upper() in _RESERVED_NAMES:
            raise ValueError(f"nom réservé Windows interdit dans le chemin : {part!r}")
    return value


def _require_nonneg_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} doit être un entier >= 0 : {value!r}")
    return value


def _planned_from_json(entry: Any) -> PlannedOperation:
    """Reconstruit une :class:`PlannedOperation` depuis une entrée du plan.

    Lève ``KeyError``, ``TypeError`` ou ``ValueError`` si l'entrée est
    invalide (``preflight_result`` vaut ``"ready"`` par défaut).
    """
    if not isinstance(entry, dict):
        raise TypeError("l'entrée n'est pas un objet JSON")
    status = entry["status"]
    if not isinstance(status, str) or status not in _STATUS_CODES:
        raise ValueError(f"statut inconnu : {status!r}")
    source_rel = _checked_relative_path(entry["source_relative_path"])
    preflight_result = entry.get("preflight_result", "ready")
    if not isinstance(preflight_result, str) or preflight_result not in _VALID_PREFLIGHT_RESULTS:
        raise ValueError(f"preflight_result invalide : {preflight_result!r}")
    preflight_error = entry.get("preflight_error")
    if preflight_error is not None and not isinstance(preflight_error, str):
        raise ValueError("preflight_error doit être une chaîne ou null")
    fingerprint = entry.get("source_integrity_fingerprint")
    if fingerprint is not None and not isinstance(fingerprint, str):
        raise ValueError("source_integrity_fingerprint doit être une chaîne ou null")
    sha256_full = entry.get("source_sha256_full")
    if sha256_full is not None and not isinstance(sha256_full, str):
        raise ValueError("source_sha256_full doit être une chaîne ou null")

    destination = entry.get("destination_relative_path")
    if destination is not None:
        destination = _checked_relative_path(destination)
    elif preflight_result == "ready":
        raise ValueError("opération prête sans destination")
    return PlannedOperation(
        status=status,
        source_relative_path=source_rel,
        source_name=Path(source_rel).name,
        source_size_bytes=_require_nonneg_int(entry["source_size_bytes"], "source_size_bytes"),
        source_mtime_ns=_require_nonneg_int(entry["source_mtime_ns"], "source_mtime_ns"),
        source_integrity_fingerprint=fingerprint,
        source_quick_hash=None,  # non conservé dans le plan (9 clés)
        source_sha256_full=sha256_full,
        destination_relative_path=destination,
        preflight_result=preflight_result,
        preflight_error=preflight_error,
        already_done=destination is not None
        and os.path.normcase(destination) == os.path.normcase(source_rel),
    )


def _validate_start_index(value: Any) -> int:
    """Valide le numéro de départ du renommage (entier >= 0, bool refusé)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise PreparationRefusedError(
            "Le numéro de départ du renommage doit être un entier >= 0 "
            f"(reçu {value!r})."
        )
    return value


def rename_numbering_width(minimum_digits: int, count: int, start_index: int = 1) -> int:
    """Largeur de remplissage des numéros pour ``count`` photos dès ``start_index``.

    Alignée sur le dernier numéro attribué :
    ``max(minimum_digits, len(str(start_index + count - 1)))``.
    Retourne ``minimum_digits`` si ``count <= 0``.
    """
    if count <= 0:
        return minimum_digits
    return max(minimum_digits, len(str(start_index + count - 1)))


def _rename_sort_key(
    photo: PhotoRecord,
    refine_fn: Callable[[datetime, str | None], datetime] | None = None,
):
    """Clé de tri des renommages par date murale croissante.

    Le décalage horaire est ignoré ; les égalités sont départagées par
    ``subsec`` (microsecondes après ``refine_with_subsec``) puis
    ``relative_path``. Les fichiers sans date viennent après, par chemin.
    """
    if photo.datetime_original is None:
        return (1, datetime.min, -1, photo.relative_path)
    naive = photo.datetime_original.replace(tzinfo=None)
    if refine_fn is None:
        from core.analysis_engine import refine_with_subsec

        refine_fn = refine_with_subsec
    refined = refine_fn(photo.datetime_original, photo.subsec)
    return (0, naive, refined.microsecond, photo.relative_path)


def _order_renames(
    ordered_kept: Sequence[PhotoRecord],
    rename_destinations: Mapping[str, str],
    *,
    ready_keys: set[str] | None = None,
) -> list[PhotoRecord]:
    """Tri topologique stable des renommages (complexité ``O(n log n)``).

    Un renommage dont la destination est occupée par la source d'un autre
    renommage ne s'exécute qu'après celui-ci ; à égalité, l'ordre de
    ``ordered_kept`` est conservé. Si ``ready_keys`` est fourni, seules ces
    sources prêtes créent ou subissent des dépendances ; les opérations non
    prêtes restent dans le plan mais sont ignorées du graphe. Lève
    :class:`RenamingConflictError` en garde-fou si un cycle subsiste entre
    opérations prêtes.
    """
    by_source = {os.path.normcase(p.relative_path): p for p in ordered_kept}
    order_index = {os.path.normcase(p.relative_path): i for i, p in enumerate(ordered_kept)}
    eligible = (
        set(by_source)
        if ready_keys is None
        else {key for key in by_source if key in ready_keys}
    )
    waiting_for: dict[str, str] = {}
    dependents: dict[str, list[str]] = {}
    for photo in ordered_kept:
        key = os.path.normcase(photo.relative_path)
        if key not in eligible:
            continue
        occupant = os.path.normcase(rename_destinations[key])
        if occupant == key or occupant not in eligible:
            continue
        waiting_for[key] = occupant
        dependents.setdefault(occupant, []).append(key)
    if not waiting_for:
        return list(ordered_kept)

    ready = [(order_index[key], key) for key in by_source if key not in waiting_for]
    heapq.heapify(ready)
    result: list[PhotoRecord] = []
    while ready:
        _, key = heapq.heappop(ready)
        result.append(by_source[key])
        for dependent in dependents.get(key, ()):
            heapq.heappush(ready, (order_index[dependent], dependent))
    if len(result) < len(by_source):
        # Garde-fou : un cycle aurait dû être refusé plus tôt.
        placed = {os.path.normcase(p.relative_path) for p in result}
        remaining = sorted(
            (key for key in by_source if key not in placed),
            key=order_index.__getitem__,
        )
        raise RenamingConflictError(
            "Dépendance circulaire de renommage détectée à l'ordonnancement.",
            conflicts=tuple(remaining),
        )
    return result


def resolve_subdir(source: Path, raw_value: Any, key: str) -> tuple[Path, str]:
    """Valide qu'un sous-dossier de configuration reste relatif à ``source``.

    Partagé avec ``services.exif_editor`` pour confiner ``preparation.prep_dir``.
    Lève :class:`PreparationRefusedError` si la valeur n'est pas une chaîne,
    n'est pas un chemin relatif sûr ou sort du dossier source (y compris via
    un lien/résolution).
    """
    if not isinstance(raw_value, str):
        raise PreparationRefusedError(f"preparation.{key} doit être une chaîne valide.")
    cleaned = raw_value.rstrip("/\\")
    try:
        validated = _checked_relative_path(cleaned)
    except ValueError as exc:
        raise PreparationRefusedError(f"preparation.{key} invalide : {exc}") from exc
    rel_posix = "/".join(validated.replace("\\", "/").split("/"))
    root_resolved = source.resolve()
    target_resolved = (source / rel_posix).resolve()
    try:
        target_resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise PreparationRefusedError(
            f"preparation.{key} sort du dossier source ({raw_value!r})."
        ) from exc
    return source / rel_posix, rel_posix


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


class DatasetPreparer:
    """Construit et exécute la préparation d'un dataset."""

    def __init__(
        self,
        config: Mapping[str, Any],
        source: Path,
        report: DatasetReport,
    ) -> None:
        self._config = config
        self._source = Path(source)
        self._report = report
        prep = config.get("preparation", {})
        self._rejected_dir, self._rejected_rel = resolve_subdir(
            self._source, prep.get("move_rejected_to", "_Rejected"), "move_rejected_to"
        )
        self._unreadable_dir, self._unreadable_rel = resolve_subdir(
            self._source,
            prep.get("move_unreadable_to", "_Rejected/Unreadable"),
            "move_unreadable_to",
        )
        self._prep_dir, self._prep_rel = resolve_subdir(
            self._source, prep.get("prep_dir", "_prep"), "prep_dir"
        )
        integrity_mode = str(prep.get("integrity_mode", "partial"))
        if integrity_mode not in _INTEGRITY_MODES:
            raise PreparationRefusedError(
                f"preparation.integrity_mode invalide : {integrity_mode!r}."
            )
        self._integrity_mode = integrity_mode
        self._held_operation_lock: _DatasetOperationLock | None = None

    # -- chemins ------------------------------------------------------------

    @contextmanager
    def operation_lock(self) -> Iterator[None]:
        """Verrouille le dataset ; réentrant sur cette instance dans un même run."""
        if self._held_operation_lock is not None:
            yield
            return
        lock = _DatasetOperationLock(self._source)
        lock.acquire()
        self._held_operation_lock = lock
        try:
            yield
        finally:
            self._held_operation_lock = None
            lock.release()

    def _safe_relative_path(self, relative_path: str | Path) -> Path:
        try:
            return file_operations.safe_dataset_path(self._source, relative_path)
        except (ValueError, OSError) as exc:
            raise PreparationRefusedError(str(exc)) from exc

    def _safe_artifact_path(self, path: Path) -> Path:
        try:
            relative = path.relative_to(self._source)
        except ValueError as exc:
            raise PreparationRefusedError(
                f"Artefact hors du dataset : {path}"
            ) from exc
        return self._safe_relative_path(relative)

    def _validate_prep_artifacts(self) -> None:
        for path in (self._prep_dir, self.plan_path, self.mapping_path, self.manifest_path):
            self._safe_artifact_path(path)

    def _validate_relocation_artifacts(self) -> None:
        self._safe_artifact_path(self._rejected_dir)
        self._safe_artifact_path(self._unreadable_dir)

    def _validate_all_artifacts(self) -> None:
        self._validate_prep_artifacts()
        self._validate_relocation_artifacts()

    @property
    def plan_path(self) -> Path:
        return self._prep_dir / PLAN_FILENAME

    @property
    def mapping_path(self) -> Path:
        return self._prep_dir / MAPPING_FILENAME

    @property
    def manifest_path(self) -> Path:
        return self._prep_dir / MANIFEST_FILENAME

    # -- vérification préalable (worker de précontrôle) --------------

    def precheck(self) -> PreparationPrecheck:
        """Vérifie l'existence d'artefacts de préparation préexistants.

        Un ``_prep/`` sans ``preparation_plan.json`` ni ``rename_mapping.csv``
        (même contenant d'autres fichiers ou le manifeste) ne bloque pas. Un
        ``_Rejected/`` vide ou réduit à des sous-dossiers vides ne compte pas
        comme existant (``rejected_exists`` exige fichier, lien ou dossier
        illisible). Les blocages suivent ``reject_if_rejected_exists`` et
        ``reject_if_prep_dir_exists``.
        """
        prep = self._config.get("preparation", {})
        rejected_exists = _ext(self._rejected_dir).is_dir() and _directory_has_content(
            self._rejected_dir
        )
        if (
            not rejected_exists
            and not _is_within(self._unreadable_dir, self._rejected_dir)
            and _ext(self._unreadable_dir).is_dir()
            and _directory_has_content(self._unreadable_dir)
        ):
            rejected_exists = True

        prep_dir_exists = _ext(self._prep_dir).is_dir()
        mapping_readable = self._mapping_readable()
        plan_readable = self._plan_readable()

        rejected_blocks = rejected_exists and bool(prep.get("reject_if_rejected_exists", True))
        prep_blocks = (
            prep_dir_exists
            and bool(prep.get("reject_if_prep_dir_exists", True))
            and (_path_lexists(self.plan_path) or _path_lexists(self.mapping_path))
        )
        artifact_exists = rejected_blocks or prep_blocks
        can_proceed = not artifact_exists

        if not artifact_exists:
            message = "Aucun artefact de préparation préexistant : la préparation peut démarrer."
        elif mapping_readable:
            message = (
                "Le dossier _Rejected/ (ou _prep/) existe déjà dans le dossier source. "
                "Une préparation a déjà été effectuée. Que voulez-vous faire ?"
            )
        else:
            message = (
                "Le dossier _Rejected/ (ou _prep/) existe déjà mais aucun fichier "
                "rename_mapping.csv lisible n'a été trouvé. Déplacez ou renommez "
                "manuellement ce dossier avant de relancer la préparation."
            )
        return PreparationPrecheck(
            can_proceed=can_proceed,
            rejected_exists=rejected_exists,
            prep_dir_exists=prep_dir_exists,
            rename_mapping_readable=mapping_readable,
            plan_readable=plan_readable,
            message=message,
        )

    def _mapping_readable(self) -> bool:
        """Vrai si ``rename_mapping.csv`` existe, est non vide et valide.

        Accepte l'en-tête seul et tolère une dernière ligne tronquée.
        """
        if not _ext(self.mapping_path).is_file():
            return False
        try:
            fieldnames, _rows = _parse_mapping(self.mapping_path, collect_rows=False)
        except PreparationRefusedError:
            return False
        return fieldnames is not None

    def _plan_readable(self) -> bool:
        """Vrai si ``preparation_plan.json`` est présent et chargeable."""
        try:
            self.load_plan()
        except PreparationRefusedError:
            return False
        return True

    # -- construction du plan (aperçu) ---------------------------

    def build_plan(
        self,
        dataset_name: str,
        decisions: DecisionSnapshot,
        *,
        keep_names: bool = False,
        start_index: int = 1,
    ) -> PreparationPlan:
        """Construit le plan complet avec précontrôle de chaque fichier.

        Ordonne les déplacements (rejetées puis non exploitables) suivis des
        renommages en ordre topologique. Avec ``keep_names=True``, les photos
        conservées gardent leur nom (``already_done=True``) et un
        ``dataset_name`` vide ou invalide se replie sur
        ``report.default_dataset_name`` puis ``"dataset"``. Avec
        ``keep_names=False``, la numérotation des photos conservées démarre à
        ``start_index`` (entier >= 0, défaut 1) et la largeur de remplissage
        suit le dernier numéro attribué.

        Lève :class:`RenamingConflictError` sur conflit de destination et
        :class:`PreparationRefusedError` si aucune photo n'est conservée, si
        une photo illisible ou non supportée est marquée conservée, s'il manque
        des décisions par rapport au rapport, s'il reste des statuts
        « À examiner » (si ``reject_if_pending_review`` vaut vrai), si
        ``start_index`` est invalide ou si ``dataset_name`` est invalide avec
        ``keep_names=False``.
        """
        prep = self._config.get("preparation", {})
        start_index = _validate_start_index(start_index)
        to_review = decisions.to_review_paths()
        if bool(prep.get("reject_if_pending_review", True)) and to_review:
            raise PreparationRefusedError(
                f"{len(to_review)} photographie(s) sont encore "
                "au statut « À examiner » : la préparation est refusée."
            )
        if keep_names:
            fallback = self._report.default_dataset_name or "dataset"
            raw_name = (dataset_name or "").strip() or fallback
            try:
                name = sanitize_dataset_name(raw_name)
            except PreparationRefusedError:
                try:
                    name = sanitize_dataset_name(fallback)
                except PreparationRefusedError:
                    name = "dataset"
        else:
            name = sanitize_dataset_name(dataset_name)

        by_path = {photo.relative_path: photo for photo in self._report.photos}
        missing_decisions = sorted(path for path in by_path if path not in decisions)
        if missing_decisions:
            raise PreparationRefusedError(
                f"{len(missing_decisions)} photographie(s) du rapport n'ont pas de décision : "
                f"{', '.join(missing_decisions[:5])}"
            )
        for photo in self._report.photos:
            try:
                _checked_relative_path(photo.relative_path)
            except ValueError as exc:
                raise PreparationRefusedError(
                    f"Chemin source incompatible avec le plan ({photo.relative_path!r}) : {exc}"
                ) from exc

        kept = [by_path[p] for p in decisions.kept_paths() if p in by_path]
        rejected = [by_path[p] for p in decisions.rejected_paths() if p in by_path]
        unusable = [by_path[p] for p in decisions.unusable_paths() if p in by_path]
        if any(photo.read_result == ReadResult.UNREADABLE for photo in kept):
            raise PreparationRefusedError(
                "Une photographie illisible ne peut pas être conservée à la préparation."
            )
        unsupported_kept = [
            photo.relative_path
            for photo in kept
            if photo.read_result == ReadResult.UNSUPPORTED
        ]
        if unsupported_kept:
            raise PreparationRefusedError(
                f"{len(unsupported_kept)} fichier(s) au format non supporté ne peuvent pas être "
                f"conservés à la préparation (rejetez-les d'abord) : "
                f"{', '.join(unsupported_kept[:5])}"
            )
        if not kept:
            raise PreparationRefusedError(
                "Aucune photographie au statut Conservée : la préparation est refusée."
            )

        rename_destinations: dict[str, str] = {}
        if keep_names:
            ordered_kept = sorted(kept, key=lambda p: p.relative_path)
            for photo in ordered_kept:
                rename_destinations[os.path.normcase(photo.relative_path)] = photo.relative_path
        else:
            from core.analysis_engine import refine_with_subsec

            min_digits = _require_int_setting(
                prep.get("minimumdigits", 2), "minimumdigits", minimum=1
            )
            width = rename_numbering_width(min_digits, len(kept), start_index)
            ordered_kept = sorted(kept, key=lambda p: _rename_sort_key(p, refine_with_subsec))
            for index, photo in enumerate(ordered_kept, start=start_index):
                rename_destinations[os.path.normcase(photo.relative_path)] = (
                    f"{name}_{index:0{width}d}{photo.extension}"
                )

        moves: list[tuple[PhotoRecord, str, str]] = []
        for photo in sorted(rejected, key=lambda p: p.relative_path):
            if photo.read_result == ReadResult.UNREADABLE:
                moves.append((photo, f"{self._unreadable_rel}/{photo.relative_path}", "unusable"))
            else:
                moves.append((photo, f"{self._rejected_rel}/{photo.relative_path}", "rejected"))
        for photo in sorted(unusable, key=lambda p: p.relative_path):
            moves.append((photo, f"{self._unreadable_rel}/{photo.relative_path}", "unusable"))

        all_jobs: list[tuple[PhotoRecord, str, str]] = list(moves)
        all_jobs.extend(
            (
                photo,
                rename_destinations[os.path.normcase(photo.relative_path)],
                "kept",
            )
            for photo in ordered_kept
        )
        outcome = map_bounded_ordered(
            lambda job: self._preflight_operation(*job),
            all_jobs,
            max_workers=resolve_worker_plan(self._config).io_workers,
        )
        move_count = len(moves)
        preflight_moves = list(outcome.items[:move_count])
        preflight_renames = {
            os.path.normcase(photo.relative_path): op
            for photo, op in zip(
                ordered_kept, outcome.items[move_count:], strict=True
            )
        }

        ready_rename_keys = {
            key
            for key, op in preflight_renames.items()
            if op.preflight_result == "ready"
        }
        ready_sources = {
            os.path.normcase(op.source_relative_path)
            for op in preflight_moves
            if op.preflight_result == "ready"
        } | ready_rename_keys

        self._check_destination_conflicts(
            ordered_kept, rename_destinations, moves, ready_sources=ready_sources
        )
        execution_order = _order_renames(
            ordered_kept, rename_destinations, ready_keys=ready_rename_keys
        )

        operations: list[PlannedOperation] = list(preflight_moves)
        for photo in execution_order:
            operations.append(preflight_renames[os.path.normcase(photo.relative_path)])

        return PreparationPlan(
            dataset_name=name,
            integrity_mode=self._integrity_mode,
            created_at=_now(),
            operations=tuple(operations),
            source_path=self._source,
        )

    def _check_destination_conflicts(
        self,
        ordered_kept: Sequence[PhotoRecord],
        rename_destinations: Mapping[str, str],
        moves: Sequence[tuple[PhotoRecord, str, str]],
        *,
        ready_sources: set[str] | None = None,
    ) -> None:
        """Détecte doublons, longueur (> 255), occupants et cycles.

        Vérifie l'unicité interne et la longueur sur les déplacements de
        rejets, et les collisions complètes sur les cibles de renommage (hors
        ``destination == source``). Si ``ready_sources`` est fourni, seules les
        opérations prêtes participent aux contrôles de cibles et au graphe de
        cycles ; une cible prête occupée par une source non prête reste
        signalée. Lève :class:`RenamingConflictError` en cas de conflit.
        """
        leaving = {
            os.path.normcase(photo.relative_path)
            for photo, _, _ in moves
            if ready_sources is None or os.path.normcase(photo.relative_path) in ready_sources
        }
        rename_sources = {
            os.path.normcase(photo.relative_path): photo for photo in ordered_kept
        }
        active_kept = (
            ordered_kept
            if ready_sources is None
            else [
                photo
                for photo in ordered_kept
                if os.path.normcase(photo.relative_path) in ready_sources
            ]
        )
        ready_rename_keys = {
            os.path.normcase(photo.relative_path) for photo in active_kept
        }
        conflicts: list[str] = []

        seen_move_destinations: set[str] = set()
        for _photo, move_dest, _status in moves:
            move_key = os.path.normcase(move_dest)
            if move_key in seen_move_destinations:
                conflicts.append(
                    f"Deux déplacements visent la même destination (casse près) : {move_dest}"
                )
            seen_move_destinations.add(move_key)
            if len(Path(move_dest).name) > 255:
                conflicts.append(
                    f"Nom de destination de rejet trop long ({len(Path(move_dest).name)} > 255) : {move_dest}"
                )

        seen_destinations: set[str] = set()
        for photo in active_kept:
            destination = rename_destinations[os.path.normcase(photo.relative_path)]
            dest_key = os.path.normcase(destination)
            if dest_key in seen_destinations:
                conflicts.append(
                    f"Deux renommages visent la même destination (casse près) : {destination}"
                )
            seen_destinations.add(dest_key)
            if len(destination) > 255:
                conflicts.append(
                    f"Nom de destination trop long ({len(destination)} > 255) : {destination}"
                )
            if os.path.normcase(destination) == os.path.normcase(photo.relative_path):
                continue  # déjà conforme : opération sans effet
            occupant_path = self._source / destination
            if not _path_lexists(occupant_path):
                continue
            occupant = os.path.normcase(destination)
            if occupant in leaving:
                continue  # l'occupant part en phase 1
            if occupant in rename_sources:
                occupant_photo = rename_sources[occupant]
                occupant_dest = rename_destinations[occupant]
                if os.path.normcase(occupant_dest) == occupant:
                    conflicts.append(
                        f"La destination {destination} est occupée par {occupant_photo.filename} "
                        "qui ne quitte pas sa place (déjà nommé conformément)."
                    )
                elif ready_sources is not None and occupant not in ready_sources:
                    conflicts.append(
                        f"La destination {destination} est occupée par {occupant_photo.filename} "
                        "qui ne peut pas être déplacé (source modifiée ou illisible au précontrôle)."
                    )
                continue  # sinon, l'occupant part avant (dépendance gérée)
            conflicts.append(
                f"La destination {destination} est occupée par un fichier hors plan "
                "(fichier ignoré, modifié ou étranger)."
            )

        # Détection de cycles dans les dépendances de renommage (opérations prêtes).
        graph: dict[str, str] = {}
        for photo in active_kept:
            source_key = os.path.normcase(photo.relative_path)
            destination = rename_destinations[source_key]
            if os.path.normcase(destination) == source_key:
                continue
            occupant = os.path.normcase(destination)
            if occupant in ready_rename_keys:
                graph[source_key] = occupant
        # Au plus un successeur par nœud : un parcours avec marquage suffit.
        state: dict[str, int] = {}
        for start in graph:
            if start in state:
                continue
            chain: list[str] = []
            node = start
            while node in graph and node not in state:
                state[node] = 1
                chain.append(node)
                node = graph[node]
            if state.get(node) == 1:
                conflicts.append(
                    "Cycle de dépendances de renommage détecté (destinations occupées "
                    "en chaîne fermée) ; choisissez un autre nom de dataset."
                )
                break
            for visited in chain:
                state[visited] = 2

        if conflicts:
            raise RenamingConflictError(
                "Conflits de renommage détectés — la préparation ne démarre pas.",
                conflicts=tuple(dict.fromkeys(conflicts)),
            )

    def _preflight_operation(
        self, photo: PhotoRecord, destination: str, decision_status: str = "kept"
    ) -> PlannedOperation:
        """Précontrôle un fichier avant inscription au plan.

        Compare taille, ``mtime_ns`` et empreinte partielle à l'analyse ; en
        mode ``full``, calcule aussi le SHA-256 complet (``failed_io`` s'il
        échoue).
        """
        already_done = os.path.normcase(destination) == os.path.normcase(photo.relative_path)

        def planned(
            result: str,
            error: str | None,
            *,
            size: int,
            mtime_ns: int,
            fingerprint: str | None = None,
            sha256_full: str | None = None,
        ) -> PlannedOperation:
            return PlannedOperation(
                status=_status_code(photo, decision_status),
                source_relative_path=photo.relative_path,
                source_name=photo.filename,
                source_size_bytes=size,
                source_mtime_ns=mtime_ns,
                source_integrity_fingerprint=fingerprint,
                source_quick_hash=photo.quick_hash,
                source_sha256_full=sha256_full,
                destination_relative_path=destination,
                preflight_result=result,
                preflight_error=error,
                already_done=already_done,
            )

        try:
            path = self._safe_relative_path(photo.relative_path)
            self._safe_relative_path(destination)
        except PreparationRefusedError as exc:
            return planned(
                "failed_io", str(exc),
                size=photo.size_bytes, mtime_ns=photo.mtime_ns,
            )
        ext_path = _ext(path)
        try:
            current = os.stat(ext_path)
        except FileNotFoundError:
            return planned(
                "failed_io", "source introuvable au précontrôle",
                size=photo.size_bytes, mtime_ns=photo.mtime_ns,
            )
        except OSError as exc:
            return planned(
                "failed_io",
                f"accès impossible à la source au précontrôle : {exc.strerror or exc}",
                size=photo.size_bytes, mtime_ns=photo.mtime_ns,
            )
        size, mtime_ns = current.st_size, current.st_mtime_ns
        if size != photo.size_bytes or mtime_ns != photo.mtime_ns:
            return planned(
                "skipped_source_changed", "taille ou mtime_ns différente de l'analyse",
                size=size, mtime_ns=mtime_ns,
            )
        fingerprint = compute_integrity_fingerprint(ext_path)
        if photo.integrity_fingerprint is None or fingerprint is None:
            return planned(
                "skipped_integrity_unavailable", "empreinte partielle indisponible",
                size=size, mtime_ns=mtime_ns, fingerprint=fingerprint,
            )
        if fingerprint != photo.integrity_fingerprint:
            return planned(
                "skipped_source_changed", "empreinte partielle différente de l'analyse",
                size=size, mtime_ns=mtime_ns, fingerprint=fingerprint,
            )
        sha256_full = None
        if self._integrity_mode == "full":
            sha256_full = compute_sha256_full(ext_path)
            if sha256_full is None:
                return planned(
                    "failed_io", "SHA-256 complet indisponible au précontrôle",
                    size=size, mtime_ns=mtime_ns, fingerprint=fingerprint,
                )
        return planned(
            "ready", None, size=size, mtime_ns=mtime_ns,
            fingerprint=fingerprint, sha256_full=sha256_full,
        )

    # -- écriture des artefacts ----------------------------------------------

    def _write_plan(self, plan: PreparationPlan) -> None:
        """Écrit ``preparation_plan.json`` atomiquement sur disque."""
        self._validate_prep_artifacts()
        ensure_directory(self._prep_dir)
        _write_text_durable(
            self.plan_path,
            json.dumps(plan.to_json(), ensure_ascii=False, indent=2),
            exclusive=True,
        )
        LOGGER.info("Plan de préparation écrit : %s", self.plan_path)

    def _write_manifest(
        self,
        plan: PreparationPlan,
        is_resume: bool,
        archived_dirs: Sequence[str],
        counts: Mapping[str, int],
    ) -> None:
        self._validate_prep_artifacts()
        payload = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "prepared_at": _timestamp_str(),
            "app_version": self._report.app_version,
            "dataset_name": plan.dataset_name,
            "source_path": str(self._source),
            "is_resume": is_resume,
            "archived_dirs": list(archived_dirs),
            "preparation_config": _jsonable(self._config.get("preparation", {})),
            "counts": dict(counts),
        }
        _write_text_durable(
            self.manifest_path, json.dumps(payload, ensure_ascii=False, indent=2)
        )

    # -- exécution ------------------------------------------------------------

    def _refuse_if_artifacts_exist(self) -> None:
        """Refuse d'écraser un plan ou un journal existants.

        Ils sont l'unique base d'une reprise : ``execute`` ne les remplace
        pas. Contrôlé par ``reject_if_prep_dir_exists`` (tests uniquement si
        faux) ; teste l'existence via ``_path_lexists``.
        """
        prep = self._config.get("preparation", {})
        if not bool(prep.get("reject_if_prep_dir_exists", True)):
            return
        existing = [
            path.name for path in (self.plan_path, self.mapping_path) if _path_lexists(path)
        ]
        if existing:
            raise PreparationRefusedError(
                f"{' et '.join(existing)} existe déjà dans {self._prep_dir} : reprenez la "
                "préparation ou archivez le dossier avant de recommencer."
            )

    def _move_and_record(
        self,
        base: dict[str, Any],
        operation: PlannedOperation,
        source_path: Path,
        destination_path: Path,
        done_result: str,
    ) -> PreparationOperation:
        try:
            source_path = self._safe_relative_path(operation.source_relative_path)
            if operation.destination_relative_path is None:
                return _row(base, operation, "failed_other", "destination absente du plan")
            destination_path = self._safe_relative_path(
                operation.destination_relative_path
            )
        except PreparationRefusedError as exc:
            return _row(base, operation, "failed_io", str(exc))
        if operation.already_done:
            return _row(base, operation, "skipped_already_done", "")
        if _path_lexists(destination_path):
            return _row(base, operation, "skipped_collision", "destination déjà occupée")
        try:
            ensure_directory(destination_path.parent)
            source_path = self._safe_relative_path(operation.source_relative_path)
            destination_path = self._safe_relative_path(
                operation.destination_relative_path
            )
            move_or_rename(source_path, destination_path)
            _fsync_rename_parents(source_path, destination_path)
        except PreparationRefusedError as exc:
            return _row(base, operation, "failed_io", str(exc))
        except FileOperationError as exc:
            LOGGER.error("Opération en échec pour %s : %s", operation.source_relative_path, exc)
            return _row(base, operation, exc.result_code, str(exc))
        except OSError as exc:
            LOGGER.error("Opération en échec pour %s : %s", operation.source_relative_path, exc)
            return _row(base, operation, "failed_io", str(exc))
        LOGGER.info(
            "%s : %s → %s",
            done_result,
            operation.source_relative_path,
            operation.destination_relative_path,
        )
        return _row(base, operation, done_result, "")

    def execute(
        self,
        plan: PreparationPlan,
        cancel_check: Callable[[], bool] | None = None,
        callbacks: PreparationCallbacks | None = None,
        archived_dirs: Sequence[str] = (),
    ) -> PreparationSummary:
        """Exécute un plan sous verrou non bloquant, avec journal ligne par ligne.

        Le plan et le journal sont créés sans écrasement avant toute opération.
        En cas d'annulation, le manifeste est omis et ``is_cancelled`` est vrai.
        Une seconde opération sur le dataset est refusée immédiatement.
        """
        with self.operation_lock():
            return self._execute_unlocked(
                plan,
                cancel_check=cancel_check,
                callbacks=callbacks,
                archived_dirs=archived_dirs,
            )

    def _validate_execute_plan(self, plan: PreparationPlan) -> PreparationPlan:
        """Revalide un plan direct avant toute écriture d'artefact."""
        if not isinstance(plan, PreparationPlan):
            raise PreparationRefusedError("Plan de préparation invalide.")
        try:
            expected = os.path.normcase(str(self._source.resolve()))
            received = os.path.normcase(str(plan.source_path.resolve()))
        except (OSError, RuntimeError) as exc:
            raise PreparationRefusedError(
                f"Impossible de valider plan.source_path : {exc}"
            ) from exc
        if received != expected:
            raise PreparationRefusedError(
                "plan.source_path ne correspond pas au dataset en cours."
            )
        return self._plan_from_payload(plan.to_json())

    def _execute_unlocked(
        self,
        plan: PreparationPlan,
        cancel_check: Callable[[], bool] | None = None,
        callbacks: PreparationCallbacks | None = None,
        archived_dirs: Sequence[str] = (),
    ) -> PreparationSummary:
        cancel = cancel_check or (lambda: False)
        plan = self._validate_execute_plan(plan)
        self._validate_all_artifacts()
        self._refuse_if_artifacts_exist()
        self._check_free_space(callbacks)

        self._write_plan(plan)
        rows: list[PreparationOperation] = []
        cancelled = False
        with JournalCSV(self.mapping_path) as journal:
            self._validate_prep_artifacts()
            try:
                journal.create()
            except BaseException:
                try:
                    _ext(self.plan_path).unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            total = len(plan.operations)
            for index, operation in enumerate(plan.operations):
                if cancel():
                    cancelled = True
                    LOGGER.warning("Préparation annulée entre deux opérations")
                    break
                _emit_progress(callbacks, index, total, operation.source_relative_path)
                row = self._execute_operation(
                    operation, integrity_mode=plan.integrity_mode
                )
                journal.append(_row_dict(row))
                rows.append(row)
                _emit_file_processed(
                    callbacks,
                    row.source_relative_path, row.operation_result, row.operation_error,
                )
            _emit_progress(callbacks, len(rows), total, "Finalisation…")

        if not cancelled:
            summary = _summary_from_rows(
                rows, self._source, self._prep_dir, is_resume=False,
                archived_dirs=tuple(archived_dirs),
            )
            self._write_manifest(
                plan, is_resume=False, archived_dirs=archived_dirs, counts=_summary_counts(summary)
            )
            return summary
        return _summary_from_rows(
            rows, self._source, self._prep_dir, is_resume=False,
            archived_dirs=tuple(archived_dirs), is_cancelled=True,
        )

    def _execute_operation(
        self, operation: PlannedOperation, integrity_mode: str | None = None
    ) -> PreparationOperation:
        """Exécute une opération prête ou reporte son refus de précontrôle.

        Les opérations non ``ready`` sont journalisées sans être retentées.
        Toute erreur d'E/S est isolée en ligne ``failed_*`` sans interrompre
        les suivantes ; une source introuvable (``FileNotFoundError``) est
        classée ``skipped_source_missing``.
        """
        base = _base_dict(operation)
        if operation.preflight_result != "ready":
            result = operation.preflight_result
            error = operation.preflight_error or result
            return _row(base, operation, result, error)
        if not operation.destination_relative_path:
            return _row(base, operation, "failed_other", "destination absente du plan")

        source_path = self._source / operation.source_relative_path
        destination_path = self._source / operation.destination_relative_path

        try:
            current_stat = os.stat(_ext(source_path))
        except FileNotFoundError:
            return _row(base, operation, "skipped_source_missing", "source absente à l'exécution")
        except OSError as exc:
            return _row(
                base,
                operation,
                "failed_io",
                f"accès impossible à la source à l'exécution : {exc.strerror or exc}",
            )
        if (current_stat.st_size, current_stat.st_mtime_ns) != (
            operation.source_size_bytes, operation.source_mtime_ns
        ):
            return _row(
                base, operation, "skipped_source_changed",
                "taille ou mtime_ns modifiée entre le précontrôle et l'exécution",
            )

        if not self._identity_matches_plan(source_path, operation, integrity_mode):
            return _row(
                base, operation, "skipped_source_changed",
                "empreinte modifiée entre le précontrôle et l'exécution",
            )

        done_result = "moved" if operation.status in ("Rejected", "Unreadable") else "renamed"
        return self._move_and_record(base, operation, source_path, destination_path, done_result)

    # -- reprise -------------------------------------------------------

    def load_plan(self) -> PreparationPlan:
        """Charge et revalide ``preparation_plan.json`` sans suivre de lien."""
        self._validate_prep_artifacts()
        ext_plan = _ext(self.plan_path)
        if not ext_plan.is_file():
            raise PreparationRefusedError(
                f"preparation_plan.json introuvable : {self.plan_path}"
            )
        try:
            payload = json.loads(ext_plan.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PreparationRefusedError(f"preparation_plan.json illisible : {exc}") from exc
        return self._plan_from_payload(payload)

    def _plan_from_payload(self, payload: Any) -> PreparationPlan:
        """Revalide un plan sérialisé et tous les chemins de ses opérations."""
        if not isinstance(payload, dict):
            raise PreparationRefusedError(
                "preparation_plan.json : structure inattendue (objet JSON attendu)."
            )
        if payload.get("schema_version") != PLAN_SCHEMA_VERSION:
            raise PreparationRefusedError(
                f"preparation_plan.json : schéma {payload.get('schema_version')!r} non pris "
                f"en charge (attendu : {PLAN_SCHEMA_VERSION})."
            )
        entries = payload.get("operations")
        if not isinstance(entries, list):
            raise PreparationRefusedError(
                "preparation_plan.json : la liste « operations » est absente ou invalide."
            )
        if "integrity_mode" not in payload:
            raise PreparationRefusedError(
                "preparation_plan.json : « integrity_mode » absent."
            )
        integrity_mode = payload["integrity_mode"]
        if not isinstance(integrity_mode, str) or integrity_mode not in _INTEGRITY_MODES:
            raise PreparationRefusedError(
                f"preparation_plan.json : mode d'intégrité inconnu : {integrity_mode!r}."
            )
        algorithm = payload.get("integrity_fingerprint_algorithm")
        if algorithm != FINGERPRINT_ALGORITHM:
            raise PreparationRefusedError(
                f"preparation_plan.json : algorithme d'empreinte absent ou incompatible ({algorithm!r})."
            )
        dataset_name = payload.get("dataset_name")
        if not isinstance(dataset_name, str) or not dataset_name.strip():
            raise PreparationRefusedError(
                "preparation_plan.json : « dataset_name » absent ou invalide."
            )

        operations: list[PlannedOperation] = []
        seen_sources: set[str] = set()
        seen_destinations: set[str] = set()
        for number, entry in enumerate(entries, start=1):
            try:
                op = _planned_from_json(entry)
            except (KeyError, TypeError, ValueError) as exc:
                raise PreparationRefusedError(
                    f"preparation_plan.json : opération n°{number} invalide ({exc})."
                ) from exc
            try:
                self._safe_relative_path(op.source_relative_path)
                if op.destination_relative_path is not None:
                    self._safe_relative_path(op.destination_relative_path)
            except PreparationRefusedError as exc:
                raise PreparationRefusedError(
                    f"preparation_plan.json : opération n°{number} non sûre ({exc})."
                ) from exc
            src_key = os.path.normcase(op.source_relative_path)
            if src_key in seen_sources:
                raise PreparationRefusedError(
                    f"preparation_plan.json : source dupliquée à l'opération n°{number} "
                    f"({op.source_relative_path!r})."
                )
            seen_sources.add(src_key)
            if op.preflight_result == "ready":
                if not op.source_integrity_fingerprint:
                    raise PreparationRefusedError(
                        f"preparation_plan.json : empreinte partielle absente à l'opération n°{number}."
                    )
                if integrity_mode == "full" and not op.source_sha256_full:
                    raise PreparationRefusedError(
                        f"preparation_plan.json : SHA-256 complet absent en mode full "
                        f"(opération n°{number})."
                    )
                if op.destination_relative_path is not None:
                    dest_key = os.path.normcase(op.destination_relative_path)
                    if dest_key in seen_destinations:
                        raise PreparationRefusedError(
                            f"preparation_plan.json : destination dupliquée "
                            f"({op.destination_relative_path!r})."
                        )
                    seen_destinations.add(dest_key)
            operations.append(op)
        return PreparationPlan(
            dataset_name=dataset_name,
            integrity_mode=integrity_mode,
            created_at=_parse_timestamp(payload.get("created_at")),
            operations=tuple(operations),
            source_path=self._source,
        )

    def resume(
        self,
        cancel_check: Callable[[], bool] | None = None,
        callbacks: PreparationCallbacks | None = None,
    ) -> PreparationSummary:
        """Reprend une préparation interrompue sous verrou non bloquant.

        Le plan fait foi, y compris pour ``integrity_mode``. Les lignes déjà
        présentes sont relues, validées strictement contre le plan (identité,
        statut, destination, vocabulaire fermé des résultats) puis vérifiées
        par identité ; le journal reste en ajout seul. Une seconde opération
        sur le dataset est refusée.
        """
        with self.operation_lock():
            return self._resume_unlocked(cancel_check=cancel_check, callbacks=callbacks)

    def _resume_unlocked(
        self,
        cancel_check: Callable[[], bool] | None = None,
        callbacks: PreparationCallbacks | None = None,
    ) -> PreparationSummary:
        cancel = cancel_check or (lambda: False)
        self._validate_all_artifacts()
        plan = self.load_plan()
        integrity_mode = plan.integrity_mode
        plan_by_source = {
            os.path.normcase(op.source_relative_path): op for op in plan.operations
        }
        existing_rows = read_mapping_rows(self.mapping_path)
        done_by_source: dict[str, dict[str, str]] = {}
        rows: list[PreparationOperation] = []
        for raw_row in existing_rows:
            op_row = _validate_csv_operation(_row_from_csv(raw_row), plan_by_source)
            done_by_source[os.path.normcase(op_row.source_relative_path)] = raw_row
            rows.append(op_row)

        cancelled = False
        with JournalCSV(self.mapping_path) as journal:
            self._validate_prep_artifacts()
            journal.open_for_append()
            total = len(plan.operations)
            processed = 0
            for index, operation in enumerate(plan.operations):
                if cancel():
                    cancelled = True
                    LOGGER.warning("Reprise annulée entre deux opérations")
                    break
                _emit_progress(callbacks, index, total, operation.source_relative_path)
                previous = done_by_source.get(os.path.normcase(operation.source_relative_path))
                if previous is not None:
                    new_row = self._reconcile_previous_row(
                        operation, previous, integrity_mode=integrity_mode
                    )
                elif operation.preflight_result != "ready":
                    # Bloquée au précontrôle : reportée, jamais retentée.
                    new_row = _row(
                        _base_dict(operation), operation, operation.preflight_result,
                        operation.preflight_error or operation.preflight_result,
                    )
                else:
                    new_row = self._resume_execute(operation, integrity_mode=integrity_mode)
                processed = index + 1
                if new_row is None:
                    continue  # déjà journalisée et cohérente
                journal.append(_row_dict(new_row))
                rows.append(new_row)
                _emit_file_processed(
                    callbacks,
                    new_row.source_relative_path, new_row.operation_result, new_row.operation_error,
                )
            _emit_progress(callbacks, processed, total, "Finalisation…")

        summary = _summary_from_rows(
            _latest_per_source(rows), self._source, self._prep_dir,
            is_resume=True, archived_dirs=(), is_cancelled=cancelled,
        )
        if not cancelled:
            self._write_manifest(
                plan, is_resume=True, archived_dirs=(), counts=_summary_counts(summary)
            )
        return summary

    def _reconcile_previous_row(
        self,
        operation: PlannedOperation,
        previous: Mapping[str, str],
        integrity_mode: str | None = None,
    ) -> PreparationOperation | None:
        """Vérifie une ligne déjà présente dans le CSV.

        Retourne ``None`` si la ligne est cohérente ou déjà en échec/ignorée
        (jamais rejouée), sinon une ligne ``skipped_destination_mismatch``.
        """
        result = previous.get("operation_result") or ""
        if result in ("renamed", "moved", "skipped_already_done"):
            if not operation.destination_relative_path:
                return _row(
                    _base_dict(operation), operation, "skipped_destination_mismatch",
                    "destination absente du plan",
                )
            destination = self._source / operation.destination_relative_path
            if self._identity_matches_plan(destination, operation, integrity_mode):
                return None  # terminée et vérifiée
            msg = (
                "identité du fichier déjà conforme non conforme au plan"
                if result == "skipped_already_done"
                else "destination absente ou identité non conforme au plan"
            )
            return _row(_base_dict(operation), operation, "skipped_destination_mismatch", msg)
        # skipped_collision, skipped_source_missing, skipped_source_changed,
        # skipped_destination_mismatch, skipped_integrity_unavailable,
        # failed_* : jamais rejouées automatiquement, signalées au résumé.
        return None

    def _resume_execute(
        self, operation: PlannedOperation, integrity_mode: str | None = None
    ) -> PreparationOperation:
        """Exécute ou réconcilie une opération ``ready`` sans ligne CSV.

        Si la source est absente mais que la destination présente l'identité
        attendue par le plan, l'opération est considérée réussie.
        """
        base = _base_dict(operation)
        if not operation.destination_relative_path:
            return _row(base, operation, "failed_other", "destination absente du plan")
        source_path = self._source / operation.source_relative_path
        destination_path = self._source / operation.destination_relative_path
        done_result = "moved" if operation.status in ("Rejected", "Unreadable") else "renamed"

        if _path_lexists(source_path):
            if not self._identity_matches_plan(source_path, operation, integrity_mode):
                return _row(
                    base, operation, "skipped_source_changed",
                    "source modifiée par rapport au plan",
                )
            return self._move_and_record(
                base, operation, source_path, destination_path, done_result
            )

        # Source absente : la destination peut être le résultat d'une
        # interruption entre l'opération et l'écriture de sa ligne.
        if _path_lexists(destination_path):
            if self._identity_matches_plan(destination_path, operation, integrity_mode):
                return _row(base, operation, done_result, "")
            return _row(
                base, operation, "skipped_destination_mismatch",
                "destination substituée (identité non conforme au plan)",
            )
        return _row(base, operation, "skipped_source_missing", "source et destination absentes")

    def _identity_matches_plan(
        self,
        path: Path,
        operation: PlannedOperation,
        integrity_mode: str | None = None,
    ) -> bool:
        """Vérifie taille, ``st_mtime_ns`` et empreinte (SHA-256 en mode full).

        Utilise ``integrity_mode`` du plan (sinon la configuration). Échoue
        (pas d'acceptation silencieuse) si le plan omet l'empreinte requise.
        """
        mode = integrity_mode or self._integrity_mode
        try:
            relative = path.relative_to(self._source)
            self._safe_relative_path(relative)
        except (ValueError, PreparationRefusedError):
            return False
        ext_path = _ext(path)
        if not identity_matches(ext_path, operation.source_size_bytes, operation.source_mtime_ns):
            return False
        if not operation.source_integrity_fingerprint:
            return False
        if compute_integrity_fingerprint(ext_path) != operation.source_integrity_fingerprint:
            return False
        if mode == "full":
            if not operation.source_sha256_full:
                return False
            if compute_sha256_full(ext_path) != operation.source_sha256_full:
                return False
        return True

    # -- divers ---------------------------------------------------------------

    def _check_free_space(self, callbacks: PreparationCallbacks | None) -> None:
        try:
            usage = shutil.disk_usage(_ext(self._source))
        except OSError:
            return
        if usage.free < MIN_FREE_SPACE_BYTES:
            message = (
                f"Espace disque faible ({usage.free / (1024 * 1024):.0f} Mo libres, "
                "seuil 100 Mo) : la préparation ne copie aucune photo mais écrit "
                "ses artefacts dans _prep/."
            )
            LOGGER.warning("%s", message)
            _emit_error(callbacks, message)

    def archive_artifacts(self) -> tuple[str, ...]:
        """Archive les artefacts existants sous verrou et les recrée vides.

        Retourne ``()`` s'il n'y a rien à archiver. Une seconde opération sur
        le dataset est refusée immédiatement, sans file d'attente.
        """
        with self.operation_lock():
            return self._archive_artifacts_unlocked()

    def _archive_artifacts_unlocked(self) -> tuple[str, ...]:
        self._validate_all_artifacts()
        if (
            _is_within(self._prep_dir, self._rejected_dir)
            or _is_within(self._rejected_dir, self._prep_dir)
            or _is_within(self._prep_dir, self._unreadable_dir)
            or _is_within(self._unreadable_dir, self._prep_dir)
        ):
            raise PreparationRefusedError(
                "prep_dir ne peut pas coïncider avec ni être imbriqué dans le dossier des rejets."
            )

        prep = self._config.get("preparation", {})
        max_retries = _require_int_setting(
            prep.get("archive_max_retries", 5), "archive_max_retries", minimum=0
        )
        names: list[str] = []
        recreate: list[str] = []

        def add_unique(target: list[str], value: str) -> None:
            if value not in target:
                target.append(value)

        unreadable_in_rejected = _is_within(self._unreadable_dir, self._rejected_dir)

        if _ext(self._rejected_dir).is_dir():
            if "/" in self._rejected_rel:
                raise PreparationRefusedError(
                    f"Archivage impossible pour un sous-dossier imbriqué : {self._rejected_rel!r}"
                )
            add_unique(names, self._rejected_rel)
            add_unique(recreate, self._rejected_rel)
            if unreadable_in_rejected:
                add_unique(recreate, self._unreadable_rel)

        if not unreadable_in_rejected and _ext(self._unreadable_dir).is_dir():
            if "/" in self._unreadable_rel:
                raise PreparationRefusedError(
                    f"Archivage impossible pour un sous-dossier imbriqué : {self._unreadable_rel!r}"
                )
            add_unique(names, self._unreadable_rel)
            add_unique(recreate, self._unreadable_rel)

        if _ext(self._prep_dir).is_dir():
            if "/" in self._prep_rel:
                raise PreparationRefusedError(
                    f"Archivage impossible pour un sous-dossier imbriqué : {self._prep_rel!r}"
                )
            add_unique(names, self._prep_rel)
            add_unique(recreate, self._prep_rel)

        if not names:
            return ()
        return file_operations.archive_existing_directories(
            self._source,
            names,
            timestamp_format=str(prep.get("archive_timestamp_format", "%Y-%m-%d_%H%M%S")),
            max_retries=max_retries,
            recreate=recreate,
        )


# ---------------------------------------------------------------------------
# Aides : statuts, lignes, résumé.
# ---------------------------------------------------------------------------


def _directory_has_content(directory: Path) -> bool:
    """Vrai si ``directory`` contient un fichier ou lien à toute profondeur.

    Un dossier ne contenant que des sous-dossiers vides (comme
    ``_Rejected/Unreadable/`` après archivage) est considéré vide. En cas
    d'erreur de parcours, retourne ``True`` par prudence.
    """
    unreadable: list[OSError] = []
    for root, dirs, files in os.walk(_ext(directory), onerror=unreadable.append):
        if files or any(os.path.islink(os.path.join(root, name)) for name in dirs):
            return True
    return bool(unreadable)


def _status_code(photo: PhotoRecord, decision_status: str = "kept") -> str:
    """Code de statut CSV : ``Accepted``, ``Rejected`` ou ``Unreadable``.

    ``Unreadable`` est réservé à ``ReadResult.UNREADABLE`` (prioritaire sur
    ``decision_status``) ; un fichier ``metadata_only`` rejeté ou un fichier
    ``unsupported`` reçoit ``Rejected``.
    """
    if photo.read_result == ReadResult.UNREADABLE:
        return "Unreadable"
    if decision_status == "rejected" or photo.read_result == ReadResult.UNSUPPORTED:
        return "Rejected"
    return "Accepted"


def _row(base: Mapping[str, Any], operation: PlannedOperation, result: str, error: str) -> PreparationOperation:
    return PreparationOperation(
        timestamp=base["timestamp"],
        status=base["status"],
        source_relative_path=base["source_relative_path"],
        source_name=base["source_name"],
        source_size_bytes=base["source_size_bytes"],
        source_mtime_ns=base["source_mtime_ns"],
        source_integrity_fingerprint=base.get("source_integrity_fingerprint") or None,
        source_quick_hash=base.get("source_quick_hash") or None,
        source_sha256_full=base.get("source_sha256_full") or None,
        destination_relative_path=operation.destination_relative_path,
        destination_name=Path(operation.destination_relative_path).name
        if operation.destination_relative_path
        else None,
        operation_result=result,
        # Une ligne CSV = un enregistrement : neutralise les sauts de ligne.
        operation_error=(error or "").replace("\r", " ").replace("\n", " "),
    )


def _base_dict(operation: PlannedOperation) -> dict[str, Any]:
    return {
        "timestamp": _timestamp_str(),
        "status": operation.status,
        "source_relative_path": operation.source_relative_path,
        "source_name": operation.source_name,
        "source_size_bytes": operation.source_size_bytes,
        "source_mtime_ns": operation.source_mtime_ns,
        "source_integrity_fingerprint": operation.source_integrity_fingerprint or "",
        "source_quick_hash": operation.source_quick_hash or "",
        "source_sha256_full": operation.source_sha256_full or "",
    }


def _row_dict(row: PreparationOperation) -> dict[str, Any]:
    return {
        "timestamp": row.timestamp,
        "status": row.status,
        "source_relative_path": row.source_relative_path,
        "source_name": row.source_name,
        "source_size_bytes": row.source_size_bytes,
        "source_mtime_ns": row.source_mtime_ns,
        "source_integrity_fingerprint": row.source_integrity_fingerprint or "",
        "source_quick_hash": row.source_quick_hash or "",
        "source_sha256_full": row.source_sha256_full or "",
        "destination_relative_path": row.destination_relative_path or "",
        "destination_name": row.destination_name or "",
        "operation_result": row.operation_result,
        "operation_error": row.operation_error,
    }


def _row_from_csv(row: Mapping[str, str | None]) -> PreparationOperation:
    """Convertit une ligne du journal CSV en :class:`PreparationOperation`.

    Les champs absents ou vides deviennent ``0`` pour taille/mtime, ``None``
    pour empreintes, hachages et destination, et ``""`` sinon. Lève
    :class:`PreparationRefusedError` si un champ numérique est invalide.
    """

    def text(key: str) -> str:
        return row.get(key) or ""

    def number(key: str) -> int:
        value = text(key)
        if not value:
            return 0
        try:
            return int(value)
        except ValueError as exc:
            raise PreparationRefusedError(
                f"rename_mapping.csv : valeur numérique invalide pour {key} : {value!r}"
            ) from exc

    return PreparationOperation(
        timestamp=text("timestamp"),
        status=text("status"),
        source_relative_path=text("source_relative_path"),
        source_name=text("source_name"),
        source_size_bytes=number("source_size_bytes"),
        source_mtime_ns=number("source_mtime_ns"),
        source_integrity_fingerprint=text("source_integrity_fingerprint") or None,
        source_quick_hash=text("source_quick_hash") or None,
        source_sha256_full=text("source_sha256_full") or None,
        destination_relative_path=text("destination_relative_path") or None,
        destination_name=text("destination_name") or None,
        operation_result=text("operation_result"),
        operation_error=text("operation_error"),
    )


def _validate_csv_operation(
    operation: PreparationOperation,
    plan_by_source: Mapping[str, PlannedOperation],
) -> PreparationOperation:
    """Vérifie la cohérence stricte d'une ligne relue avec le plan."""
    if operation.status not in _STATUS_CODES:
        raise PreparationRefusedError(
            f"rename_mapping.csv : statut inconnu : {operation.status!r}"
        )
    result = operation.operation_result
    if result not in _VALID_OPERATION_RESULTS:
        raise PreparationRefusedError(
            f"rename_mapping.csv : résultat d'opération inconnu : {result!r}"
        )
    source_key = os.path.normcase(operation.source_relative_path)
    if not operation.source_relative_path or source_key not in plan_by_source:
        raise PreparationRefusedError(
            f"rename_mapping.csv : source inconnue du plan ({operation.source_relative_path!r})."
        )
    planned = plan_by_source[source_key]
    expected_destination_name = (
        Path(planned.destination_relative_path).name
        if planned.destination_relative_path
        else None
    )
    expected_fields = (
        ("status", planned.status, operation.status),
        ("source_relative_path", planned.source_relative_path, operation.source_relative_path),
        ("source_name", planned.source_name, operation.source_name),
        ("source_size_bytes", planned.source_size_bytes, operation.source_size_bytes),
        ("source_mtime_ns", planned.source_mtime_ns, operation.source_mtime_ns),
        (
            "source_integrity_fingerprint",
            planned.source_integrity_fingerprint,
            operation.source_integrity_fingerprint,
        ),
        ("source_sha256_full", planned.source_sha256_full, operation.source_sha256_full),
        (
            "destination_relative_path",
            planned.destination_relative_path,
            operation.destination_relative_path,
        ),
        ("destination_name", expected_destination_name, operation.destination_name),
    )
    for field_name, expected, actual in expected_fields:
        if actual != expected:
            raise PreparationRefusedError(
                f"rename_mapping.csv : champ {field_name} incohérent avec le plan "
                f"pour {planned.source_relative_path!r} "
                f"(attendu {expected!r}, lu {actual!r})."
            )
    if planned.preflight_result != "ready":
        if result != planned.preflight_result:
            raise PreparationRefusedError(
                f"rename_mapping.csv : résultat {result!r} incohérent avec le précontrôle "
                f"du plan ({planned.preflight_result!r}) pour {planned.source_relative_path!r}."
            )
    elif result in ("renamed", "moved"):
        expected_result = (
            "moved" if planned.status in ("Rejected", "Unreadable") else "renamed"
        )
        if result != expected_result:
            raise PreparationRefusedError(
                f"rename_mapping.csv : résultat {result!r} incohérent avec le statut "
                f"{planned.status!r} du plan pour {planned.source_relative_path!r}."
            )
    elif result == "skipped_already_done" and not planned.already_done:
        raise PreparationRefusedError(
            "rename_mapping.csv : résultat 'skipped_already_done' incohérent avec le plan "
            f"pour {planned.source_relative_path!r}."
        )
    return operation


def _latest_per_source(rows: Sequence[PreparationOperation]) -> list[PreparationOperation]:
    """Dernière ligne de chaque source, dans l'ordre de première apparition.

    Le journal étant en ajout seul, une source peut y figurer plusieurs fois
    (par exemple ``renamed`` puis ``skipped_destination_mismatch`` après
    reprise). Le résumé ne retient ainsi qu'un état final par source.
    """
    latest: dict[str, PreparationOperation] = {}
    for row in rows:
        latest[os.path.normcase(row.source_relative_path)] = row
    return list(latest.values())


def _summary_counts(summary: PreparationSummary) -> dict[str, int]:
    return {
        "accepted": summary.accepted_count,
        "rejected": summary.rejected_count,
        "unreadable": summary.unreadable_count,
        "renamed": summary.renamed_count,
        "moved": summary.moved_count,
        "failed": summary.failed_count,
        "skipped": summary.skipped_count,
    }


def _summary_from_rows(
    rows: Sequence[PreparationOperation],
    source: Path,
    prep_dir: Path,
    is_resume: bool,
    archived_dirs: tuple[str, ...],
    is_cancelled: bool = False,
) -> PreparationSummary:
    """Construit le résumé depuis les lignes du journal.

    ``is_cancelled`` marque une exécution interrompue : le résumé est partiel
    et ne peut pas être « réussi » (``PreparationSummary.is_successful``).
    """
    return PreparationSummary(
        prepared_at=_now(),
        is_resume=is_resume,
        archived_dirs=archived_dirs,
        source_path=source,
        prep_dir=prep_dir,
        accepted_count=sum(1 for r in rows if r.status == "Accepted"),
        rejected_count=sum(1 for r in rows if r.status == "Rejected"),
        unreadable_count=sum(1 for r in rows if r.status == "Unreadable"),
        renamed_count=sum(1 for r in rows if r.operation_result == "renamed"),
        moved_count=sum(1 for r in rows if r.operation_result == "moved"),
        failed_count=sum(1 for r in rows if r.operation_result.startswith("failed_")),
        skipped_count=sum(1 for r in rows if r.operation_result.startswith("skipped_")),
        operations=tuple(rows),
        is_cancelled=is_cancelled,
    )


def check_summary_invariants(summary: PreparationSummary) -> list[str]:
    """Vérifie les invariants du résumé et retourne la liste des violations."""
    violations: list[str] = []
    ops = summary.operations
    if summary.accepted_count + summary.rejected_count + summary.unreadable_count != len(ops):
        violations.append("la somme des statuts != nombre d'opérations")
    if (
        summary.renamed_count + summary.moved_count + summary.failed_count + summary.skipped_count
        != len(ops)
    ):
        violations.append("la somme des issues != nombre d'opérations")
    if summary.renamed_count > summary.accepted_count:
        violations.append("renamed_count > accepted_count")
    if summary.moved_count > summary.rejected_count + summary.unreadable_count:
        violations.append("moved_count > rejected_count + unreadable_count")
    for op in ops:
        if op.operation_error and not (
            op.operation_result.startswith("failed_") or op.operation_result.startswith("skipped_")
        ):
            violations.append(f"operation_error sans issue failed_/skipped_ : {op.source_relative_path}")
    if summary.is_resume and summary.archived_dirs:
        violations.append("is_resume avec archived_dirs non vide")
    return violations