"""Détection légère des artefacts existants d'un dossier source (sans Qt).

Ce module n'effectue ni analyse EXIF, ni lecture Pillow, ni analyse complète du
dossier : il vérifie la présence des fichiers d'artefacts de préparation
(``preparation_plan.json``, ``rename_mapping.csv``) dans le ``prep_dir``
configuré et inspecte les fichiers ``*.psx`` réguliers à la racine. Un ``.psx``
n'est retenu comme projet Metashape que si son en-tête XML (lecture bornée à
64 Kio) décrit un document Metashape et si un dossier compagnon ``<nom>.files``
existe (liens et jonctions vers un dossier suivis). Tous les accès disque
passent par ``extended_path()`` pour les chemins longs. Aucun autre contenu
n'est lu.
"""
from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from core.exceptions import PreparationRefusedError
from services import dataset_preparer, file_operations

_DEFAULT_PREP_DIR = "_prep"
_PSX_MAX_BYTES = 64 * 1024
_PSX_PATH_SUFFIX = ".files/project.zip"
_PSX_REASON_INVALID_FORMAT = "format non reconnu"
_PSX_REASON_UNREADABLE = "fichier illisible"
_PSX_REASON_MISSING_FILES = "dossier {name} manquant"


@dataclass(frozen=True, slots=True)
class PsxProject:
    """Projet Metashape valide détecté à la racine du dossier source."""

    name: str
    modified_ns: int = 0
    matches_folder: bool = False


@dataclass(frozen=True, slots=True)
class PsxRejection:
    """Fichier ``*.psx`` racine écarté par la validation, avec son motif."""

    name: str
    reason: str


@dataclass(frozen=True, slots=True)
class SourceArtifacts:
    """Artefacts détectés dans un dossier source, sans analyse préalable."""

    folder: Path
    prep_dir_rel: str = ""
    has_plan: bool = False
    has_mapping: bool = False
    psx_projects: tuple[PsxProject, ...] = ()
    ignored_psx: tuple[PsxRejection, ...] = ()

    @property
    def psx_files(self) -> tuple[str, ...]:
        """Noms des projets Metashape valides, dans l'ordre de présentation."""
        return tuple(project.name for project in self.psx_projects)

    @property
    def has_prep_artifacts(self) -> bool:
        return self.has_plan or self.has_mapping

    @property
    def resume_possible(self) -> bool:
        """Vrai si le plan et le journal de correspondance sont présents."""
        return self.has_plan and self.has_mapping

    @property
    def has_any(self) -> bool:
        return (
            self.has_prep_artifacts
            or bool(self.psx_projects)
            or bool(self.ignored_psx)
        )


def _is_regular_file(folder: Path, relative_path: str) -> bool:
    """Vérifie la présence d'un fichier régulier sans suivre de lien."""
    try:
        path = file_operations.safe_dataset_path(folder, relative_path)
        info = os.lstat(file_operations.extended_path(path))
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(info.st_mode)


def _is_directory(folder: Path, name: str) -> bool:
    """Vérifie qu'un dossier existe (liens et jonctions vers dossier suivis)."""
    try:
        info = os.stat(file_operations.extended_path(folder / name))
    except (OSError, ValueError):
        return False
    return stat.S_ISDIR(info.st_mode)


def _read_psx_bytes(path: Path) -> bytes | None:
    """Lecture bornée d'un ``.psx`` ; ``None`` en cas d'erreur d'accès."""
    try:
        with open(file_operations.extended_path(path), "rb") as handle:
            return handle.read(_PSX_MAX_BYTES + 1)
    except (OSError, ValueError):
        return None


def _validate_psx_bytes(data: bytes) -> bool:
    """Valide l'en-tête XML minimal d'un vrai projet Metashape."""
    if len(data) > _PSX_MAX_BYTES:
        return False
    stripped = data.lstrip(b"\xef\xbb\xbf \t\r\n")
    if not stripped.startswith(b"<"):
        return False
    upper = stripped.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        return False
    try:
        root = ElementTree.fromstring(stripped)
    except ElementTree.ParseError:
        return False
    tag = root.tag
    if "}" in tag:
        tag = tag.rsplit("}", 1)[1]
    if tag != "document":
        return False
    raw_path = root.attrib.get("path")
    if not isinstance(raw_path, str):
        return False
    normalized = raw_path.strip().replace("\\", "/").casefold()
    return (
        normalized.endswith(_PSX_PATH_SUFFIX)
        and len(normalized) > len(_PSX_PATH_SUFFIX)
    )


def _validate_psx_file(folder: Path, name: str) -> str | None:
    """Retourne le motif de rejet du ``.psx``, ou ``None`` s'il est valide."""
    data = _read_psx_bytes(folder / name)
    if data is None:
        return _PSX_REASON_UNREADABLE
    if not _validate_psx_bytes(data):
        return _PSX_REASON_INVALID_FORMAT
    files_dir = f"{name[:-4]}.files"
    if not _is_directory(folder, files_dir):
        return _PSX_REASON_MISSING_FILES.format(name=files_dir)
    return None


def _inspect_root_psx(
    folder: Path,
) -> tuple[tuple[PsxProject, ...], tuple[PsxRejection, ...]]:
    """Inspecte les ``*.psx`` réguliers de la racine (sans récursivité)."""
    projects: list[PsxProject] = []
    rejected: list[PsxRejection] = []
    folder_name = folder.name
    try:
        with os.scandir(file_operations.extended_path(folder)) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(".psx"):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                reason = _validate_psx_file(folder, entry.name)
                if reason is not None:
                    rejected.append(PsxRejection(entry.name, reason))
                    continue
                try:
                    modified_ns = entry.stat(follow_symlinks=False).st_mtime_ns
                except OSError:
                    modified_ns = 0
                matches = (
                    bool(folder_name)
                    and entry.name[:-4].casefold() == folder_name.casefold()
                )
                projects.append(
                    PsxProject(
                        name=entry.name,
                        modified_ns=modified_ns,
                        matches_folder=matches,
                    )
                )
    except (OSError, ValueError):
        return (), ()
    projects.sort(
        key=lambda project: (
            not project.matches_folder,
            -project.modified_ns,
            project.name.casefold(),
            project.name,
        )
    )
    rejected.sort(key=lambda item: (item.name.casefold(), item.name))
    return tuple(projects), tuple(rejected)


def _resolve_prep_dir_rel(
    folder: Path, config: Mapping[str, object] | None
) -> str | None:
    raw: object = _DEFAULT_PREP_DIR
    if config is not None:
        prep_conf = config.get("preparation", {})
        if isinstance(prep_conf, Mapping):
            raw = prep_conf.get("prep_dir", _DEFAULT_PREP_DIR)
    if not isinstance(raw, str) or not raw.strip():
        raw = _DEFAULT_PREP_DIR
    try:
        _prep_dir, prep_rel = dataset_preparer.resolve_subdir(
            folder, raw, "prep_dir"
        )
    except (PreparationRefusedError, OSError, ValueError):
        return None
    return prep_rel


def detect_source_artifacts(
    folder: Path,
    config: Mapping[str, object] | None = None,
) -> SourceArtifacts:
    """Détecte les artefacts existants dans ``folder`` sans analyse lourde."""
    raw_folder = Path(folder)
    try:
        abs_folder = Path(os.path.abspath(os.fspath(raw_folder)))
    except (OSError, TypeError, ValueError):
        return SourceArtifacts(folder=raw_folder)
    try:
        is_dir = file_operations.extended_path(abs_folder).is_dir()
    except ValueError:
        return SourceArtifacts(folder=abs_folder)
    if not is_dir:
        return SourceArtifacts(folder=abs_folder)

    psx_projects, ignored_psx = _inspect_root_psx(abs_folder)
    prep_rel = _resolve_prep_dir_rel(abs_folder, config)
    if prep_rel is None:
        return SourceArtifacts(
            folder=abs_folder,
            psx_projects=psx_projects,
            ignored_psx=ignored_psx,
        )

    prefix = prep_rel.rstrip("/") + "/"
    has_plan = _is_regular_file(
        abs_folder, prefix + dataset_preparer.PLAN_FILENAME
    )
    has_mapping = _is_regular_file(
        abs_folder, prefix + dataset_preparer.MAPPING_FILENAME
    )
    return SourceArtifacts(
        folder=abs_folder,
        prep_dir_rel=prep_rel,
        has_plan=has_plan,
        has_mapping=has_mapping,
        psx_projects=psx_projects,
        ignored_psx=ignored_psx,
    )
