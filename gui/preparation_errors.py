"""Helpers purs (sans Qt) de mise en forme des erreurs de préparation."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path, PureWindowsPath

from core.exceptions import RenamingConflictError


def conflicts_message(exc: RenamingConflictError, limit: int = 15) -> str:
    """Formate les conflits de renommage pour l'alerte utilisateur."""
    conflicts = tuple(exc.conflicts)
    if not conflicts:
        return str(exc)
    lines = [f"• {conflict}" for conflict in conflicts[:limit]]
    if len(conflicts) > limit:
        lines.append(f"… et {len(conflicts) - limit} autre(s).")
    return str(exc) + "\n\n" + "\n".join(lines)


def is_archive_permission_error(message: str) -> bool:
    """Vrai si ``message`` signale un refus d'accès lors de l'archivage."""
    lowered = message.lower()
    if "accès refusé lors de l'archivage" in lowered:
        return True
    has_archive = "archivage annulé" in lowered or "archivage" in lowered
    has_permission = (
        "permission refusée" in lowered
        or "winerror 5" in lowered
        or "access is denied" in lowered
        or "permissionerror" in lowered
        or "accès refusé" in lowered
    )
    return has_archive and has_permission


def extract_archive_paths(message: str) -> tuple[str | None, str | None]:
    """Chemins (source, archive), ``(None, None)`` si non reconnus.

    Le format « nom » (chemin) ne fournit que la source.
    """
    match = re.search(r"'(.*)'\s*->\s*'(.*)'", message)
    if match:
        return (
            match.group(1).replace("\\\\", "\\"),
            match.group(2).replace("\\\\", "\\"),
        )
    match_guillemet = re.search(r"«\s*([^»]+?)\s*»\s*\((.+?)\)(?:\.|$)", message)
    if match_guillemet:
        return match_guillemet.group(2).strip(), None
    return None, None


def folder_display_name(path_text: str | None) -> str | None:
    """Nom du dossier ; antislash ou lecteur : chemin Windows, même sous POSIX."""
    if not path_text:
        return None
    cleaned = path_text.strip()
    if "\\" in cleaned or (len(cleaned) >= 2 and cleaned[1] == ":"):
        return PureWindowsPath(cleaned).name or cleaned
    return Path(cleaned).name or cleaned


def status_text_for_error(message: str) -> str:
    """Message court destiné à la barre d'état pour une erreur de worker."""
    if not is_archive_permission_error(message):
        return message
    src, _dst = extract_archive_paths(message)
    folder_name = folder_display_name(src)
    if folder_name:
        return (
            f"Préparation annulée : accès refusé sur « {folder_name} » "
            "(dossier probablement utilisé ailleurs)."
        )
    return (
        "Préparation annulée : accès refusé lors de l'archivage "
        "(dossier probablement utilisé ailleurs)."
    )


def format_archive_partial_details(details: Mapping[str, object]) -> str:
    """Exhaustif des chemins nécessaires à la récupération d'un archivage."""
    lines: list[str] = []
    for label, key in (
        ("Renommages prévus :", "planned"),
        ("Renommages effectués :", "done"),
    ):
        entries = details.get(key) or ()
        if entries:
            lines.append(label)
            for source, destination in entries:  # type: ignore[misc]
                lines.append(f"  • {source} -> {destination}")
    rollback_errors = details.get("rollback_errors") or ()
    if rollback_errors:
        lines.append("Échecs de restauration :")
        for error in rollback_errors:  # type: ignore[misc]
            lines.append(f"  • {error}")
    return "\n".join(lines)