"""Balayage du dossier source.

Seuls les fichiers **directement contenus** dans le dossier source sont
considérés. Les sous-dossiers — y compris ``_Rejected/``, ``_prep/``,
``*.files/`` et les dossiers archivés — ne sont jamais parcourus.
"""

from __future__ import annotations

import logging
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ScanResult:
    """Résultat du balayage du dossier source."""

    source: Path
    #: Fichiers photographiques candidats (chemins issus de ``source``, triés par nom ;
    #: absolus si ``source`` l'est).
    candidates: tuple[Path, ...]
    #: Noms (relatifs à ``source``) des entrées ignorées : extension non prise en charge,
    #: lien symbolique non suivi ou cassé, entrée non régulière.
    ignored_files: tuple[str, ...]
    #: Noms des sous-dossiers détectés (jamais parcourus ; inclut les liens vers dossier
    #: si ``follow_symlinks=false``).
    subdirectories: tuple[str, ...]

    @property
    def candidate_names(self) -> tuple[str, ...]:
        return tuple(p.name for p in self.candidates)


def scan_dataset(source: Path, config: Mapping[str, object]) -> ScanResult:
    """Classe les entrées directement contenues dans ``source``, triées par nom.

    Les extensions sont comparées sans casse sur l'union de
    ``scan.pixel_extensions`` (photographies décodables par Pillow) et
    ``scan.metadata_only_extensions`` (photographies lues par ExifTool). Les
    sous-dossiers (hors liens vers dossier lorsque ``follow_symlinks=true``)
    sont listés dans ``subdirectories`` sans être parcourus ; les autres
    extensions, liens symboliques non suivis ou cassés et entrées non
    régulières sont placés dans ``ignored_files``.
    """
    source = Path(source)
    scan_cfg = cast(Mapping[str, Any], config.get("scan", {}))
    pixel_exts = {str(e).lower() for e in scan_cfg.get("pixel_extensions", ())}
    metadata_exts = {str(e).lower() for e in scan_cfg.get("metadata_only_extensions", ())}
    follow_symlinks = bool(scan_cfg.get("follow_symlinks", False))

    candidates: list[Path] = []
    ignored: list[str] = []
    subdirs: list[str] = []

    try:
        with os.scandir(source) as scandir_it:
            entries = sorted(scandir_it, key=lambda e: e.name)
    except OSError as exc:
        LOGGER.error("Impossible de lire le dossier source %s : %s", source, exc)
        raise

    for entry in entries:
        entry_name = entry.name
        entry_path = source / entry_name
        is_symlink = entry.is_symlink()
        try:
            if is_symlink:
                try:
                    target_info = os.stat(entry_path)
                except FileNotFoundError:
                    # Lien cassé : ignoré comme entrée non régulière.
                    ignored.append(entry_name)
                    continue
                effective_mode = target_info.st_mode
            else:
                # Sous Windows, stat() du DirEntry est issu de l'énumération (cache).
                info = entry.stat(follow_symlinks=False)
                effective_mode = info.st_mode
        except FileNotFoundError:
            ignored.append(entry_name)
            continue
        except OSError as exc:
            if is_symlink:
                LOGGER.error(
                    "Cible de lien inaccessible dans %s (%s) : %s",
                    source,
                    entry_name,
                    exc,
                )
            else:
                LOGGER.error(
                    "Entrée inaccessible dans %s (%s) : %s",
                    source,
                    entry_name,
                    exc,
                )
            raise
        if stat.S_ISDIR(effective_mode) and not (is_symlink and follow_symlinks):
            subdirs.append(entry_name)
            continue
        if not stat.S_ISREG(effective_mode):
            # Ni fichier régulier ni dossier retenu (socket, fifo, lien cassé, lien vers
            # dossier si follow_symlinks=true…) : ignoré.
            ignored.append(entry_name)
            continue
        if is_symlink and not follow_symlinks:
            LOGGER.debug("Lien symbolique ignoré (follow_symlinks=false) : %s", entry_path)
            ignored.append(entry_name)
            continue
        ext = entry_path.suffix.lower()
        if ext in pixel_exts or ext in metadata_exts:
            candidates.append(entry_path)
        else:
            ignored.append(entry_name)

    if subdirs:
        LOGGER.info(
            "Sous-dossiers détectés et ignorés (F01) : %s", ", ".join(subdirs[:20])
        )
    return ScanResult(
        source=source,
        candidates=tuple(candidates),
        ignored_files=tuple(ignored),
        subdirectories=tuple(subdirs),
    )


def count_candidates(source: Path, config: Mapping[str, object]) -> int:
    """Nombre de fichiers candidats (raccourci de ``len(scan_dataset(...).candidates)``)."""
    return len(scan_dataset(source, config).candidates)
