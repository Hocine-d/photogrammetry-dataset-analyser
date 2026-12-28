"""Primitives d'écriture durable partagées par les couches non Qt."""

from __future__ import annotations

import os
from pathlib import Path

from core.paths import extended_path


def fsync_directory(path: Path) -> None:
    """Synchronise un dossier via ``os.fsync`` en mode meilleur effort.

    Ignore silencieusement toute exception ``OSError`` (ouverture, fsync, fermeture).
    """
    path = extended_path(Path(path))
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
