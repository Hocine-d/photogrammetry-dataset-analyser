"""Opérations de fichiers contrôlées : déplacer, renommer, archiver.

- Jamais d'écrasement silencieux : une destination déjà occupée est
  refusée avant le renommage (``FileOperationError``) ;
- renommages par ``os.rename`` uniquement, sans repli par copie : un
  échec (par exemple entre deux volumes) est remonté tel quel ;
- chemins longs Windows : préfixe ``\\\\?\\`` appliqué par
  ``extended_path`` à partir de 248 caractères ;
- archivage transactionnel des dossiers préexistants avec rollback
  inverse ;
- ``safe_dataset_path`` : confinement résolu et refus des liens/reparse
  points par ``lstat`` sur chaque segment, y compris pour les artefacts.

Dans ce module, seule ``archive_existing_directories`` renomme des
dossiers (rollback compris). Elle ne supprime aucun contenu : si la
recréation échoue, seuls les dossiers vides nouvellement créés pour
``recreate`` sont retirés (``rmdir``).
"""

from __future__ import annotations

import logging
import os
import stat
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import NoReturn

from core.exceptions import PreparationRefusedError
from core.paths import extended_path as _extended_path

LOGGER = logging.getLogger(__name__)


# Codes d'issue des opérations de fichiers (attribut ``result_code``).
#: Refus d'accès (``PermissionError``).
PERMISSION_RESULT = "failed_permission"
#: Toute autre ``OSError`` ; code par défaut de ``FileOperationError``.
IO_RESULT = "failed_io"
#: Autre échec : destination déjà occupée (``move_or_rename``).
OTHER_RESULT = "failed_other"

#: Caractères interdits dans un nom de dossier d'archive Windows.
_INVALID_DIRNAME_CHARS = frozenset('/\\:*?"<>|')


class FileOperationError(Exception):
    """Échec d'une opération de fichier.

    ``result_code`` porte le code d'issue (``IO_RESULT`` par défaut).
    """

    def __init__(self, message: str, result_code: str = IO_RESULT) -> None:
        super().__init__(message)
        self.result_code = result_code


class ArchivePartialError(PreparationRefusedError):
    """Archivage partiel : intervention manuelle requise.

    Levée quand un rollback n'a pas pu tout restaurer. ``details``
    contient ``rollback_errors`` (messages d'échec), ``planned``
    (couples original/archive prévus) et ``done`` (renommages réalisés
    avant l'échec).
    """

    def __init__(self, message: str, details: dict[str, object]) -> None:
        super().__init__(message)
        self.details = details


def extended_path(path: Path) -> Path:
    """Préfixe ``\\\\?\\`` pour les chemins longs sous Windows.

    Hors Windows, ``path`` est retourné tel quel. Sous Windows, le
    chemin est rendu absolu ; un chemin déjà préfixé est conservé, et
    un chemin de 248 caractères ou plus reçoit ``\\\\?\\``
    (``\\\\?\\UNC\\`` pour un chemin UNC). Lève ``ValueError`` si le
    chemin fourni est vide. Remplaçable par un double de test.
    """
    return _extended_path(path)


_REPARSE_POINT_ATTRIBUTE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _is_link_or_reparse_point(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT_ATTRIBUTE
    )


def safe_dataset_path(source: Path, relative_path: str | Path) -> Path:
    """Retourne un chemin confiné à ``source`` sans lien/reparse par segment.

    Les segments absents sont acceptés pour les futures destinations. Tout
    segment existant est inspecté par ``os.lstat`` : un lien symbolique ou un
    reparse point Windows est refusé même si sa cible reste dans le dataset.
    Lève ``ValueError`` pour une évasion ou un lien, et ``OSError`` pour les
    autres erreurs d'accès.
    """
    root = Path(os.path.abspath(os.fspath(source)))
    candidate = Path(os.path.abspath(os.fspath(root / relative_path)))
    try:
        relative = candidate.relative_to(root)
        resolved_root = root.resolve()
        resolved_candidate = candidate.resolve()
        resolved_candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError(f"Chemin hors du dataset : {candidate}") from exc

    current = root
    for part in ("", *relative.parts):
        if part:
            current = current / part
        try:
            info = os.lstat(extended_path(current))
        except FileNotFoundError:
            break
        if _is_link_or_reparse_point(info):
            raise ValueError(
                "Lien symbolique ou reparse point interdit dans le dataset : "
                f"{current}"
            )
    return candidate


def check_path_length(path: Path, limit: int = 255) -> bool:
    """Vrai si le nom final (``path.name``) est non vide et ne dépasse pas ``limit``.

    Seul le nom, extension comprise, est mesuré : pas le chemin complet.
    """
    if limit < 1 or not path.name:
        return False
    return len(path.name) <= limit


def ensure_directory(path: Path) -> None:
    """Crée un dossier (et ses parents) si nécessaire.

    Sans effet si le dossier existe déjà. Les ``OSError`` (par exemple
    ``PermissionError``, ou ``FileExistsError`` si un fichier occupe le
    chemin) ne sont pas converties en ``FileOperationError``.
    """
    extended = extended_path(path)
    extended.mkdir(parents=True, exist_ok=True)


def destination_is_free(path: Path) -> bool:
    """Vrai si rien n'occupe la destination.

    Un lien symbolique, même cassé, l'occupe. Une destination
    inaccessible est considérée comme libre (``lexists`` ne lève pas).
    """
    return not os.path.lexists(extended_path(path))


def move_or_rename(source: Path, destination: Path) -> None:
    """Déplace ou renomme ; refuse d'écraser une destination existante.

    Appelle ``os.rename`` (atomique sur un même volume) sans repli par
    copie : un renommage impossible, par exemple entre deux volumes,
    reste une erreur. La destination est testée juste avant, sans
    verrou. Lève :class:`FileOperationError` avec le code :

    - ``failed_other`` si la destination existe déjà (un lien
      symbolique, même cassé, l'occupe) ou sur ``FileExistsError`` ;
    - ``failed_permission`` sur ``PermissionError`` ;
    - ``failed_io`` pour toute autre ``OSError``.
    """
    src = extended_path(source)
    dst = extended_path(destination)
    # ``lexists`` ne lève jamais et ne suit pas les liens symboliques.
    # Une erreur d'accès sur la destination ressort donc de
    # ``os.rename`` sous forme de FileOperationError, ce qui préserve le
    # rollback de l'archivage.
    if os.path.lexists(dst):
        raise FileOperationError(
            f"la destination existe déjà : {destination}", result_code=OTHER_RESULT
        )
    try:
        os.rename(src, dst)
    except FileExistsError as exc:
        raise FileOperationError(
            f"la destination existe déjà : {destination}", result_code=OTHER_RESULT
        ) from exc
    except PermissionError as exc:
        raise FileOperationError(
            f"permission refusée : {exc}", result_code=PERMISSION_RESULT
        ) from exc
    except OSError as exc:
        raise FileOperationError(f"erreur d'entrée/sortie : {exc}", result_code=IO_RESULT) from exc


def remove_empty_directory(path: Path) -> bool:
    """Retire un dossier vide (annule une recréation d'archivage).

    Retourne Vrai si le dossier a été retiré ; Faux, sans lever
    d'exception, pour toute ``OSError`` (dossier non vide, absent ou
    inaccessible) ou ``ValueError`` (chemin vide).
    """
    try:
        extended_path(path).rmdir()
        return True
    except (OSError, ValueError):
        return False


# ---------------------------------------------------------------------------
# Archivage transactionnel.
# ---------------------------------------------------------------------------


def _permission_refused_message(action: str, directory_name: str, target_path: Path) -> str:
    """Message explicite pour un refus d'accès pendant l'archivage.

    ``action`` complète « lors de » (« l'archivage » ou
    « la création »), ``directory_name`` est le dossier concerné et
    ``target_path`` son chemin, repris dans le message.
    """
    return (
        f"Archivage annulé : accès refusé lors de {action} de « {directory_name} » "
        f"({target_path}). Vérifiez qu'aucun fichier ou programme "
        f"(Explorateur, Excel, terminal, Metashape…) n'utilise ce dossier "
        f"et que vous disposez des droits d'écriture."
    )


def _validate_archive_names(names: Sequence[str], *, allow_nested: bool) -> list[str]:
    """Valide et dédoublonne des noms de sous-dossiers relatifs à ``source``."""
    unique: list[str] = []
    seen: set[str] = set()
    for raw in names:
        if not isinstance(raw, str) or not raw.strip():
            raise PreparationRefusedError(f"Nom de dossier invalide : {raw!r}")
        normalized = raw.rstrip("/\\").replace("\\", "/")
        win_path = PureWindowsPath(normalized)
        parts = normalized.split("/")
        if (
            not normalized
            or win_path.drive
            or win_path.root
            or any(part in ("", ".", "..") for part in parts)
            or any(
                ord(ch) < 32 or ch in _INVALID_DIRNAME_CHARS - {"/"}
                for part in parts
                for ch in part
            )
        ):
            raise PreparationRefusedError(f"Chemin de dossier non relatif interdit : {raw!r}")
        if any(not check_path_length(Path(part)) for part in parts):
            raise PreparationRefusedError(
                f"Nom de dossier trop long (limite 255 caractères) : {raw!r}"
            )
        if not allow_nested and "/" in normalized:
            raise PreparationRefusedError(f"Sous-dossier imbriqué interdit à l'archivage : {raw!r}")
        key = os.path.normcase(normalized)
        if key not in seen:
            seen.add(key)
            unique.append(normalized)
    return unique


def _checked_timestamp(rendered: str, raw_format: str) -> str:
    if not rendered.strip() or any(
        ord(ch) < 32 or ch in _INVALID_DIRNAME_CHARS for ch in rendered
    ):
        raise PreparationRefusedError(
            f"Format d'horodatage d'archive invalide ({raw_format!r}) : {rendered!r}."
        )
    return rendered


def _create_dir_tracked(source: Path, rel_name: str, created: list[Path]) -> None:
    """Crée ``source / rel_name`` en refusant tout segment lien/reparse point.

    Seuls les dossiers nouvellement créés sont mémorisés dans ``created``.
    """
    seen = set(created)
    current = source
    parts = Path(rel_name).parts
    for part in parts:
        current = current / part
        ext_cur = extended_path(current)
        try:
            info = os.lstat(ext_cur)
        except FileNotFoundError:
            info = None
        if info is not None:
            if _is_link_or_reparse_point(info):
                raise PreparationRefusedError(
                    "Lien symbolique ou reparse point interdit dans le dataset : "
                    f"{current}"
                )
            if not stat.S_ISDIR(info.st_mode):
                raise FileExistsError(
                    f"Un fichier occupe le chemin du dossier : {current}"
                )
        else:
            ensure_directory(current)
            if current not in seen:
                seen.add(current)
                created.append(current)


def _rollback_or_raise(
    source: Path,
    action: str,
    failed_name: str,
    planned: Sequence[tuple[str, str]],
    done: Sequence[tuple[str, str]],
    exc: Exception,
    *,
    is_permission: bool,
) -> NoReturn:
    """Exécute le rollback inverse puis lève l'exception métier attendue."""
    rollback_errors = _rollback_renames(source, done)
    if rollback_errors:
        raise ArchivePartialError(
            "archivage partiel — intervention manuelle requise",
            {"rollback_errors": rollback_errors, "planned": list(planned), "done": list(done)},
        ) from exc
    if is_permission:
        raise PreparationRefusedError(
            _permission_refused_message(action, failed_name, source / failed_name)
        ) from exc
    raise PreparationRefusedError(f"Archivage annulé (rollback réussi) : {exc}") from exc


def archive_existing_directories(
    source: Path,
    directory_names: Sequence[str],
    timestamp_format: str = "%Y-%m-%d_%H%M%S",
    max_retries: int = 5,
    recreate: Sequence[str] = (),
    clock: Callable[[], datetime] | None = None,
) -> tuple[str, ...]:
    """Archive les dossiers préexistants par renommage horodaté.

    ``directory_names`` liste des sous-dossiers directs de ``source`` : ceux qui
    n'existent pas ou ne sont pas des dossiers sont ignorés. Chaque
    dossier est renommé ``<nom>_<horodatage>``.

    - un seul horodatage (``timestamp_format``), capturé avant le
      premier renommage ; ``clock`` permet d'injecter l'heure ;
    - en cas de collision (avec une entrée de ``source``, dossier ou
      fichier, ou avec un autre nom planifié, en tenant compte de la casse
      système), suffixe ``_2``, ``_3``… jusqu'à ``max_retries`` noms essayés
      au total (nom de base compris), sinon :class:`PreparationRefusedError` ;
    - précontrôle : aucun renommage tant que tous les noms cibles ne
      sont pas libres, ne dépassent pas 255 caractères (`check_path_length`)
      avec des segments `recreate` valides, et que chaque dossier existe
      toujours (existence et type seulement, pas les droits d'accès) ;
    - échec d'un renommage : rollback dans l'ordre inverse puis
      :class:`PreparationRefusedError` (message dédié pour un refus
      d'accès) ; si le rollback échoue, lève
      :class:`ArchivePartialError` (« archivage partiel — intervention
      manuelle requise »). Le rollback ne supprime rien ;
    - ``recreate`` : noms de dossiers créés vides (sans erreur s'ils
      existent déjà) une fois tous les renommages faits, y compris des
      noms non archivés, en refusant tout segment lien symbolique ou
      reparse point (``lstat`` par segment) ; ignoré si aucun dossier n'a
      été archivé. En cas d'échec : retrait des seuls dossiers vides créés
      lors de cet appel (``rmdir``), puis rollback, avec les mêmes
      exceptions que ci-dessus.

    Retourne les noms d'archive (après renommage, relatifs à ``source``)
    dans l'ordre de ``directory_names`` ; tuple vide si rien à archiver.
    Une ``OSError`` lors de la lecture de ``source`` n'est pas
    interceptée.
    """
    if max_retries < 1:
        raise PreparationRefusedError(
            f"max_retries doit valoir au moins 1 (reçu : {max_retries!r})."
        )
    valid_names = _validate_archive_names(directory_names, allow_nested=False)
    valid_recreate = _validate_archive_names(recreate, allow_nested=True)

    existing: list[str] = []
    for name in valid_names:
        try:
            info = os.stat(extended_path(source / name))
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(info.st_mode):
            existing.append(name)
    if not existing:
        return ()

    now = clock() if clock is not None else datetime.now()
    try:
        raw_timestamp = now.strftime(timestamp_format)
    except ValueError as exc:
        raise PreparationRefusedError(
            f"Format d'horodatage d'archive invalide ({timestamp_format!r}) : {exc}"
        ) from exc
    timestamp = _checked_timestamp(raw_timestamp, timestamp_format)

    # Précontrôle : calcul de tous les noms cibles et vérification des
    # collisions (insensible à la casse sous Windows via normcase).
    planned: list[tuple[str, str]] = []  # (original, archive)
    ext_source = extended_path(source)
    used_names: set[str] = {os.path.normcase(name) for name in os.listdir(ext_source)}
    for name in existing:
        base = f"{name}_{timestamp}"
        target = base
        attempt = 1
        while os.path.normcase(target) in used_names and attempt < max_retries:
            attempt += 1
            target = f"{base}_{attempt}"
        if os.path.normcase(target) in used_names:
            raise PreparationRefusedError(
                f"Impossible de trouver un nom d'archive libre pour {name} "
                f"après {max_retries} tentatives."
            )
        if not check_path_length(Path(target)):
            raise PreparationRefusedError(
                f"Nom d'archive trop long (limite 255 caractères) : {target!r}"
            )
        used_names.add(os.path.normcase(target))
        planned.append((name, target))

    # Revérification de l'existence et du type (un renommage à blanc est
    # impossible sans effet de bord) ; les droits ne sont pas testés.
    for name, _ in planned:
        try:
            info = os.stat(extended_path(source / name))
        except FileNotFoundError as exc:
            raise PreparationRefusedError(f"Le dossier {name} n'est plus accessible.") from exc
        if not stat.S_ISDIR(info.st_mode):
            raise PreparationRefusedError(f"Le dossier {name} n'est plus accessible.")

    LOGGER.info("Archivage planifié : %s", ", ".join(f"{a} → {b}" for a, b in planned))

    # Renommages ; ``done`` mémorise les réussis pour le rollback
    # inverse.
    done: list[tuple[str, str]] = []
    current_original = planned[0][0]
    try:
        for original, archive in planned:
            current_original = original
            move_or_rename(source / original, source / archive)
            done.append((original, archive))
    except FileOperationError as exc:
        LOGGER.error("Échec du renommage d'archivage (%s) : %s", current_original, exc)
        _rollback_or_raise(
            source,
            "l'archivage",
            current_original,
            planned,
            done,
            exc,
            is_permission=exc.result_code == PERMISSION_RESULT,
        )

    # Création des dossiers de ``recreate`` ; échec → retrait des
    # seuls dossiers vides créés ici, puis rollback.
    created: list[Path] = []
    current_recreate = ""
    try:
        for name in valid_recreate:
            current_recreate = name
            _create_dir_tracked(source, name, created)
    except (OSError, PreparationRefusedError) as exc:
        LOGGER.error("Création des nouveaux dossiers impossible : %s", exc)
        for path in reversed(created):
            remove_empty_directory(path)
        _rollback_or_raise(
            source,
            "la création",
            current_recreate,
            planned,
            done,
            exc,
            is_permission=isinstance(exc, PermissionError),
        )

    LOGGER.info("Dossiers archivés : %s", ", ".join(archive for _, archive in planned))
    return tuple(archive for _, archive in planned)


def _rollback_renames(source: Path, done: Sequence[tuple[str, str]]) -> list[str]:
    """Restaure les dossiers déjà renommés, dans l'ordre inverse.

    Poursuit après un échec ; retourne les messages d'erreur
    (``<archive> → <original> : <erreur>``), liste vide si tout est
    restauré.
    """
    errors: list[str] = []
    for original, archive in reversed(list(done)):
        try:
            move_or_rename(source / archive, source / original)
            LOGGER.info("Rollback : %s restauré en %s", archive, original)
        except FileOperationError as exc:
            LOGGER.error("Rollback impossible (%s → %s) : %s", archive, original, exc)
            errors.append(f"{archive} → {original} : {exc}")
    return errors