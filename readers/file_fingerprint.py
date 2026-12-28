"""Empreintes d'intégrité, identité et synchronisation de dossiers.

Algorithme d'empreinte partielle ``sha256_size_head4k_tail4k_v1`` ::

    SHA256(
        b"PDFA-PARTIAL-V1\\0"
        + st_size (8 octets non signés big-endian)
        + échantillon
    )

- fichier de taille ≤ 8192 octets : l'échantillon est le contenu
  complet ;
- fichier plus grand : les 4096 premiers puis les 4096 derniers octets.

La lecture de contenu est donc plafonnée à 8192 octets par calcul. La
taille et ``st_mtime_ns`` sont lues avant et après l'échantillonnage ;
si l'une change, l'empreinte est indisponible (``None``) et un
avertissement est journalisé. Le paramètre optionnel ``expected_identity``
exige en outre que cet état initial corresponde au ``stat()`` déjà obtenu
par l'appelant, sans lecture supplémentaire. Cette empreinte ne prouve pas l'identité
binaire complète du fichier ; elle sert notamment au contrôle de
fraîcheur, au filtrage rapide des doublons, à la préparation, à la
reprise et à l'audit du module EXIF.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import BinaryIO

from core.durable_io import (
    fsync_directory as fsync_directory,  # réexport (façade historique)
)
from core.paths import extended_path

LOGGER = logging.getLogger(__name__)

#: Identifiant de l'algorithme, consigné dans les plans de préparation.
FINGERPRINT_ALGORITHM = "sha256_size_head4k_tail4k_v1"

#: Préfixe fixe rendant la construction non ambiguë.
_PREFIX = b"PDFA-PARTIAL-V1\x00"

#: Taille maximale de l'échantillon de contenu.
SAMPLE_LIMIT = 8192
_HEAD = 4096
_TAIL = 4096

#: Taille des blocs de lecture pour le SHA-256 complet.
_FULL_HASH_CHUNK = 1024 * 1024


def _read_sample(fh: BinaryIO, size: int) -> bytes | None:
    """Lit l'échantillon de contenu (``None`` si lecture incomplète)."""
    if size <= SAMPLE_LIMIT:
        sample = fh.read(SAMPLE_LIMIT)
        if len(sample) != size:
            LOGGER.warning("Échantillon incomplet (taille attendue %d, lue %d)", size, len(sample))
            return None
        return sample
    head = fh.read(_HEAD)
    if len(head) != _HEAD:
        LOGGER.warning("Échantillon incomplet (tête : %d octets)", len(head))
        return None
    fh.seek(max(0, size - _TAIL))
    tail = fh.read(_TAIL)
    if len(tail) != _TAIL:
        LOGGER.warning("Échantillon incomplet (queue : %d octets)", len(tail))
        return None
    return head + tail


def compute_integrity_fingerprint(
    path: Path, *, expected_identity: tuple[int, int] | None = None
) -> str | None:
    """Calcule l'empreinte partielle hexadécimale d'un fichier.

    Si ``expected_identity`` vaut ``(size, mtime_ns)``, l'état initial doit
    aussi correspondre à cette identité. Retourne ``None`` en cas d'erreur
    d'E/S, de lecture incomplète ou de modification avant/pendant l'échantillon.
    """
    path = extended_path(Path(path))
    try:
        stat_before = path.stat()
        if expected_identity is not None and (
            stat_before.st_size,
            stat_before.st_mtime_ns,
        ) != expected_identity:
            LOGGER.warning("Fichier modifié avant l'échantillonnage : %s", path)
            return None
        size = stat_before.st_size
        with path.open("rb") as fh:
            sample = _read_sample(fh, size)
        stat_after = path.stat()
    except OSError as exc:
        LOGGER.warning("Empreinte partielle indisponible pour %s : %s", path, exc)
        return None
    if sample is None:
        return None
    if stat_before.st_size != stat_after.st_size or stat_before.st_mtime_ns != stat_after.st_mtime_ns:
        LOGGER.warning("Fichier modifié pendant l'échantillonnage : %s", path)
        return None
    digest = hashlib.sha256()
    digest.update(_PREFIX)
    digest.update(size.to_bytes(8, "big", signed=False))
    digest.update(sample)
    return digest.hexdigest()


def compute_sha256_full(path: Path) -> str | None:
    """Calcule le condensat SHA-256 complet d'un fichier.

    Lit le fichier par blocs fixes et retourne l'empreinte hexadécimale,
    ou ``None`` en journalisant un avertissement en cas d'erreur d'E/S
    (``OSError``).
    """
    path = extended_path(Path(path))
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(_FULL_HASH_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError as exc:
        LOGGER.warning("SHA-256 complet indisponible pour %s : %s", path, exc)
        return None
    return digest.hexdigest()


def stat_snapshot(path: Path) -> tuple[int, int] | None:
    """Récupère ``(st_size, st_mtime_ns)`` pour un fichier.

    Retourne ``None`` si le fichier est inaccessible.
    """
    path = extended_path(Path(path))
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_size, stat.st_mtime_ns


def identity_matches(path: Path, expected_size: int, expected_mtime_ns: int) -> bool:
    """Vérifie la taille et ``st_mtime_ns`` d'un fichier.

    Compare les valeurs réelles aux valeurs attendues et retourne
    ``False`` si le fichier est inaccessible.
    """
    snapshot = stat_snapshot(path)
    if snapshot is None:
        return False
    size, mtime_ns = snapshot
    return size == expected_size and mtime_ns == expected_mtime_ns