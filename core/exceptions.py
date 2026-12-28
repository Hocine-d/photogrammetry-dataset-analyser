"""Exceptions de l'application."""

from __future__ import annotations


class AnalyserError(Exception):
    """Erreur de base de Photogrammetry Dataset Analyser."""


class ConfigError(AnalyserError):
    """Configuration illisible ou invalide."""


class PreparationRefusedError(AnalyserError):
    """Préparation refusée avant toute opération de fichier."""


class RenamingConflictError(PreparationRefusedError):
    """Conflits de renommage détectés dans l'aperçu.

    Aucune opération de fichier n'a été effectuée ; l'utilisateur doit choisir
    un autre nom de dataset ou lever les conflits.
    """

    def __init__(self, message: str, conflicts: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.conflicts: tuple[str, ...] = tuple(conflicts)


class ExifToolError(AnalyserError):
    """Erreur du sous-système ExifTool."""


class ExifToolTimeoutError(ExifToolError):
    """Timeout d'une commande ou d'un lot ExifTool (lecture, écriture ou -stay_open)."""


class MetashapeNotFoundError(FileNotFoundError):
    """Exécutable Metashape introuvable."""
