"""Utilitaires purs de chemins, sans dépendance Qt ni service."""

from __future__ import annotations

import os
import sys
from pathlib import Path

#: Longueur (incluse) du chemin absolu à partir de laquelle le préfixe est appliqué.
LONG_PATH_THRESHOLD = 248

#: Longueur maximale d'un nom de dataset.
_DATASET_NAME_MAX_LENGTH = 100
#: Caractères interdits dans un nom de dataset (nom de fichier/dossier Windows).
_FORBIDDEN_DATASET_CHARS = frozenset('<>:"/\\|?*')
#: Noms réservés Windows (comparés avant le premier point).
_RESERVED_DATASET_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def extended_path(path: Path) -> Path:
    r"""Préfixe ``\\?\`` pour les chemins longs sous Windows.

    Hors Windows, ``path`` est retourné tel quel. Sous Windows, le chemin est
    rendu absolu ; un chemin déjà préfixé est conservé, et un chemin de 248
    caractères ou plus reçoit ``\\?\`` (``\\?\UNC\`` pour un chemin UNC).
    Lève ``ValueError`` si le chemin fourni est vide.
    """
    raw = os.fspath(path)
    text_raw = os.fsdecode(raw) if isinstance(raw, bytes) else raw
    if not text_raw or not text_raw.strip():
        raise ValueError("Chemin vide interdit dans extended_path().")
    if sys.platform != "win32":
        return path if isinstance(path, Path) else Path(text_raw)
    if text_raw.startswith("//?/"):
        text_raw = "\\\\?\\" + text_raw[4:].replace("/", "\\")
    if text_raw.startswith("\\\\?\\"):
        return Path(text_raw)
    text = os.path.abspath(text_raw)
    if text.startswith("\\\\?\\"):
        return Path(text)
    if len(text) >= LONG_PATH_THRESHOLD:
        if text.startswith("\\\\"):
            # Chemin UNC : \\serveur\partage\… devient
            # \\?\UNC\serveur\partage\…
            return Path("\\\\?\\UNC\\" + text[2:])
        return Path("\\\\?\\" + text)
    return Path(text)


def validate_dataset_name(name: str) -> str:
    """Valide un nom de dataset simple et sûr (nom de fichier Windows).

    Retourne le nom débarrassé des espaces de début et de fin (``strip()``
    retire aussi les blancs de contrôle tels que tabulation ou retour ligne
    en bordure). Après ce nettoyage, refuse un nom vide, ``.`` ou ``..``, trop
    long, commençant par un tiret, terminé par un point, contenant un
    caractère interdit/contrôle ou réservé sous Windows.
    """
    if not isinstance(name, str):
        raise ValueError("Nom de dataset invalide.")
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("Le nom de dataset ne peut pas être vide.")
    if len(cleaned) > _DATASET_NAME_MAX_LENGTH:
        raise ValueError(
            f"Le nom de dataset dépasse {_DATASET_NAME_MAX_LENGTH} caractères "
            f"({len(cleaned)})."
        )
    if cleaned in (".", ".."):
        raise ValueError(f"Nom de dataset invalide : {cleaned!r}.")
    if cleaned.startswith("-"):
        raise ValueError("Le nom de dataset ne peut pas commencer par un tiret.")
    if cleaned.endswith((".", " ")):
        raise ValueError(
            "Le nom de dataset ne peut pas se terminer par un point ou un espace."
        )
    invalid = sorted(set(cleaned) & _FORBIDDEN_DATASET_CHARS)
    if invalid:
        raise ValueError(
            f"Le nom de dataset contient des caractères interdits : {' '.join(invalid)}"
        )
    if any(ord(char) < 32 for char in cleaned):
        raise ValueError(
            "Le nom de dataset contient des caractères de contrôle (interdits sous Windows)."
        )
    if cleaned.split(".")[0].rstrip().upper() in _RESERVED_DATASET_NAMES:
        raise ValueError(
            f"Le nom de dataset est réservé sous Windows : {cleaned!r}"
        )
    return cleaned
