"""Résolution du mode de contrôle de lecture (``full`` / ``header`` / ``auto``).

Module pur : aucune I/O disque, aucun import Qt, Pillow ni ``readers/``, et
aucun état global. Le mode ``auto`` estime le coût du décodage complet
(``full``) sur l'ensemble du dataset à partir des dimensions EXIF, de la
taille des fichiers, du format, du budget mémoire de décodage et du
parallélisme effectif (``min(max_workers, cpu_count)``), puis bascule vers
``header`` si l'estimation dépasse :data:`AUTO_FULL_BUDGET_SECONDS`.

Le mode ``header`` vérifie le fichier via ``verify()`` sans ``load()`` : pour
un JPEG, un fichier tronqué après son en-tête peut être classé ``OK``. Les
modes explicites ``full`` et ``header`` s'appliquent toujours de force.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

#: Mode effectif de contrôle de lecture appliqué par Pillow.
ReadCheckMode = Literal["full", "header"]

#: Budget maximal estimé du décodage complet avant bascule ``auto`` → ``header``.
AUTO_FULL_BUDGET_SECONDS = 30.0

#: Débit de lecture disque supposé (I/O), en octets par seconde (400 Mio/s).
ASSUMED_IO_BYTES_PER_SECOND = 400 * 1024 * 1024

#: Débit effectif de décodage pleine résolution hors draft par slot (Mpx/s).
ASSUMED_DECODE_MEGAPIXELS_PER_SECOND = 10.0

#: Diviseur de travail CPU du ``draft`` JPEG/MPO (gain réel ~1,7× à ~4,5×).
DRAFT_CPU_WORK_DIVISOR = 4.0

#: Facteur d'échelle cible du ``draft`` (aligné sur ``image_reader._DRAFT_SCALE``).
DRAFT_SCALE = 8

#: Résolution forfaitaire (pixels) quand les dimensions sont inconnues/invalides.
FALLBACK_DIMENSION_PIXELS = 12_000_000

#: Octets de décodage par pixel (aligné sur ``DecodeMemoryBudget.estimate_bytes``).
DECODE_BYTES_PER_PIXEL = 8

#: Types de fichiers éligibles au ``draft`` Pillow (aligné sur ``image_reader``).
DRAFT_FILE_TYPES = frozenset({"JPEG", "MPO"})

#: Borne entière appliquée avant toute conversion flottante.
_BOUNDED_INTEGER_MAX = 10**15

_REASON_EXPLICIT = "explicit"
_REASON_AUTO_BELOW = "auto_cost_below_budget"
_REASON_AUTO_ABOVE = "auto_cost_above_budget"
_REASON_UNKNOWN = "unknown_configured_fallback_full"


@dataclass(frozen=True, slots=True)
class ReadCheckFile:
    """Données d'entrée minimales d'un fichier pixel pour l'estimation."""

    size_bytes: int
    file_type: str | None
    width: int | None
    height: int | None


@dataclass(frozen=True, slots=True)
class ReadCheckDecision:
    """Décision unique de contrôle de lecture pour tout le dataset."""

    configured: str
    effective: ReadCheckMode
    reason: str
    pixel_file_count: int
    unknown_dimensions_count: int
    estimated_full_seconds: float
    budget_seconds: float


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _validate_positive_scalar(name: str, value: Any) -> int:
    if not _is_positive_int(value):
        raise ValueError(f"{name} doit être un entier strictement positif (reçu : {value!r})")
    return int(value)


def _validate_optional_positive_scalar(name: str, value: Any) -> int | None:
    if value is None:
        return None
    return _validate_positive_scalar(name, value)


def _draft_decoded_pixels(width: int, height: int) -> int:
    """Nombre de pixels après ``draft`` (même négociation d'échelle que Pillow)."""
    w = min(width, 10**9)
    h = min(height, 10**9)
    if w >= DRAFT_SCALE and h >= DRAFT_SCALE:
        scale = DRAFT_SCALE
    else:
        box_w = max(1, w // DRAFT_SCALE)
        box_h = max(1, h // DRAFT_SCALE)
        ratio = min(w // box_w, h // box_h)
        scale = 1
        for candidate in (8, 4, 2, 1):
            if ratio >= candidate:
                scale = candidate
                break
    dec_w = (w + scale - 1) // scale
    dec_h = (h + scale - 1) // scale
    return min(dec_w * dec_h, _BOUNDED_INTEGER_MAX)


def resolve_read_check_mode(
    files: Iterable[ReadCheckFile],
    *,
    configured: Any,
    max_workers: int,
    max_decode_memory_bytes: int,
    max_image_pixels: int | None = None,
    cpu_count: int | None = None,
) -> ReadCheckDecision:
    """Résout le mode effectif de contrôle de lecture pour un dataset.

    Les scalaires de configuration invalides lèvent :class:`ValueError` ; les
    champs d'un :class:`ReadCheckFile` invalides retombent sans exception sur
    des valeurs de repli (dimensions inconnues → 12 Mpx, taille invalide → 0).
    ``files`` est consommé en un seul passage (générateur accepté).
    """
    workers = _validate_positive_scalar("max_workers", max_workers)
    budget_bytes = _validate_positive_scalar(
        "max_decode_memory_bytes", max_decode_memory_bytes
    )
    max_pixels = _validate_optional_positive_scalar("max_image_pixels", max_image_pixels)
    cpu = _validate_optional_positive_scalar("cpu_count", cpu_count)

    effective_workers = workers if cpu is None else min(workers, cpu)

    pixel_file_count = 0
    unknown_dimensions_count = 0
    estimated_full_seconds = 0.0

    for item in files:
        pixel_file_count += 1

        width = item.width
        height = item.height
        if (
            isinstance(width, int)
            and not isinstance(width, bool)
            and width > 0
            and isinstance(height, int)
            and not isinstance(height, bool)
            and height > 0
        ):
            pixels_raw = width * height
            dims_valid = True
        else:
            pixels_raw = FALLBACK_DIMENSION_PIXELS
            dims_valid = False
            unknown_dimensions_count += 1

        bomb_rejected = (
            dims_valid
            and max_pixels is not None
            and pixels_raw > 2 * max_pixels
        )

        pixels_i = min(pixels_raw, _BOUNDED_INTEGER_MAX)
        raw_size: Any = item.size_bytes
        if (
            isinstance(raw_size, int)
            and not isinstance(raw_size, bool)
            and raw_size >= 0
        ):
            size_i = min(raw_size, _BOUNDED_INTEGER_MAX)
        else:
            size_i = 0

        io_s = size_i / ASSUMED_IO_BYTES_PER_SECOND

        file_type = item.file_type
        draft_eligible = (
            isinstance(file_type, str)
            and file_type.strip().upper() in DRAFT_FILE_TYPES
        )
        if draft_eligible:
            decode_work_px = pixels_i / DRAFT_CPU_WORK_DIVISOR
        else:
            decode_work_px = float(pixels_i)

        if (
            draft_eligible
            and dims_valid
            and width is not None
            and height is not None
        ):
            decoded_pixels = _draft_decoded_pixels(width, height)
            mem_i = max(DECODE_BYTES_PER_PIXEL, DECODE_BYTES_PER_PIXEL * decoded_pixels)
        else:
            mem_i = DECODE_BYTES_PER_PIXEL * pixels_i
        slots_i = min(effective_workers, max(1, budget_bytes // mem_i))
        if bomb_rejected:
            decode_s = 0.0
        else:
            decode_s = (
                (decode_work_px / 1_000_000)
                / ASSUMED_DECODE_MEGAPIXELS_PER_SECOND
                / slots_i
            )

        estimated_full_seconds += io_s + decode_s

    stored_configured = configured if isinstance(configured, str) else str(configured)
    effective: ReadCheckMode
    if isinstance(configured, str) and configured == "full":
        effective, reason = "full", _REASON_EXPLICIT
    elif isinstance(configured, str) and configured == "header":
        effective, reason = "header", _REASON_EXPLICIT
    elif isinstance(configured, str) and configured == "auto":
        if estimated_full_seconds > AUTO_FULL_BUDGET_SECONDS:
            effective, reason = "header", _REASON_AUTO_ABOVE
        else:
            effective, reason = "full", _REASON_AUTO_BELOW
    else:
        effective, reason = "full", _REASON_UNKNOWN

    return ReadCheckDecision(
        configured=stored_configured,
        effective=effective,
        reason=reason,
        pixel_file_count=pixel_file_count,
        unknown_dimensions_count=unknown_dimensions_count,
        estimated_full_seconds=estimated_full_seconds,
        budget_seconds=AUTO_FULL_BUDGET_SECONDS,
    )
