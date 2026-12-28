"""Tests unitaires purs (sans Qt) de gui.preparation_errors."""

from __future__ import annotations

import pytest

from core.exceptions import RenamingConflictError
from gui.preparation_errors import (
    conflicts_message,
    extract_archive_paths,
    folder_display_name,
    is_archive_permission_error,
    status_text_for_error,
)


def test_conflicts_message_truncates() -> None:
    assert conflicts_message(RenamingConflictError("Conflit")) == "Conflit"
    msg = conflicts_message(
        RenamingConflictError("Conflit", tuple(f"{i}.jpg" for i in range(20)))
    )
    assert "• 0.jpg" in msg
    assert "• 14.jpg" in msg
    assert "• 15.jpg" not in msg
    assert "… et 5 autre(s)." in msg


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Archivage annulé : accès refusé lors de l'archivage de « _Rejected ».", True),
        ("Archivage impossible : PermissionError [WinError 5] Access is denied", True),
        ("Archivage annulé (rollback réussi) : erreur d'entrée/sortie", False),
        ("accès refusé sur un fichier", False),
    ],
)
def test_is_archive_permission_error(message: str, expected: bool) -> None:
    assert is_archive_permission_error(message) is expected


def test_extract_archive_paths_and_folder_display_name() -> None:
    assert extract_archive_paths(r"échec 'C:\Data\old' -> 'C:\Data\old_2026'") == (
        r"C:\Data\old",
        r"C:\Data\old_2026",
    )
    assert extract_archive_paths(r"accès refusé de « _Rejected » (C:\Data\_Rejected)") == (
        r"C:\Data\_Rejected",
        None,
    )
    assert extract_archive_paths("Archivage annulé") == (None, None)
    assert folder_display_name(r"C:\Data\_Rejected") == "_Rejected"
    assert folder_display_name("/tmp/data/_prep") == "_prep"
    assert folder_display_name("") is None


def test_status_text_for_error() -> None:
    assert status_text_for_error("Erreur simple") == "Erreur simple"
    msg = r"Archivage annulé : accès refusé lors de l'archivage de « _Rejected » (C:\Data\_Rejected)."
    assert status_text_for_error(msg) == (
        "Préparation annulée : accès refusé sur « _Rejected » "
        "(dossier probablement utilisé ailleurs)."
    )