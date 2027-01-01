"""Lecture des images avec Pillow.

- ``read_check_mode = "header"`` : ``open()`` puis ``verify()`` en lisant
  format et dimensions sans décoder les pixels ;
- toute autre valeur (par défaut ``"full"``) : ``open()`` puis ``load()``
  (pour JPEG et MPO, ``Image.draft()`` décode à échelle réduite 1/8 quand
  ``draft=True``).

Ce module ne modifie pas ``PIL.ImageFile.LOAD_TRUNCATED_IMAGES`` (qui vaut
``False`` par défaut dans Pillow) : un fichier tronqué lève une erreur.
``Image.MAX_IMAGE_PIXELS`` est piloté via ``configure_pillow_limits()`` selon
``analysis.max_image_pixels``. ``DecompressionBombWarning`` est capturée de
façon isolée par thread, journalisée et signalée via ``bomb_warning`` ; une
``DecompressionBombError`` (comme toute autre erreur de décodage) produit un
résultat en échec (``decoded=False``).

Décodage à échelle réduite (JPEG et MPO) : lorsque ``draft=True``,
``Image.draft()`` réduit l'échelle jusqu'à 1/8 (pour les images d'au moins 8 px
par côté et à tuile unique). Toutes les données compressées sont tout de même
lues et décodées : un fichier tronqué est détecté comme en décodage pleine
taille, plus rapidement. Format et dimensions sont lus AVANT ``draft()``, car
``draft()`` réduit ``image.size``.

Reprises sur erreur : jusqu'à trois tentatives espacées de 0,5 s (1 s d'attente
au maximum) sont effectuées pour ``PermissionError`` et pour les ``OSError``
potentiellement transitoires munies d'un ``errno`` (hors erreurs de chemin ou
définitives telles que ``FileNotFoundError``, ``NotADirectoryError``,
``IsADirectoryError``, ``ENAMETOOLONG``, ``ELOOP``, ``EINVAL``, ``EBADF``,
``EFBIG``, ``ENOSPC``, ``EROFS``). Les erreurs de CONTENU levées par Pillow
(``OSError`` sans ``errno`` ni ``winerror``, dont ``UnidentifiedImageError``) et
les autres exceptions échouent immédiatement sans réessai.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import re
import sys
import threading
import time
import warnings
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TextIO, cast

from PIL import Image, UnidentifiedImageError

LOGGER = logging.getLogger(__name__)

#: Nombre de tentatives d'ouverture d'un fichier verrouillé.
LOCK_RETRIES = 3
LOCK_RETRY_DELAY_S = 0.5

#: Nombre d'octets par pixel pour l'estimation mémoire d'un décodage.
_ESTIMATED_BYTES_PER_PIXEL = 4
#: Marge de sécurité appliquée à l'estimation.
_MEMORY_SAFETY_FACTOR = 2
#: Formats pour lesquels Pillow sait décoder à échelle réduite, et facteur utilisé.
_DRAFT_FORMATS = frozenset({"JPEG", "MPO"})
_DRAFT_SCALE = 8
#: Longueur maximale d'un message d'erreur court dans les rapports.
_MAX_ERROR_LENGTH = 200
#: Seuil de longueur absolue (inclus) pour le préfixe long-path Windows ``\\?\``.
_LONG_PATH_THRESHOLD = 248

#: Codes ``errno`` définitifs pour lesquels un réessai est inutile.
_NON_RETRYABLE_ERRNOS: frozenset[int] = frozenset(
    code
    for name in (
        "ENOENT",
        "ENOTDIR",
        "EISDIR",
        "ENAMETOOLONG",
        "ELOOP",
        "EINVAL",
        "EBADF",
        "EFBIG",
        "ENOSPC",
        "EROFS",
        "EFAULT",
        "ENXIO",
        "ENODEV",
    )
    if (code := getattr(errno, name, None)) is not None
)

_PILLOW_INIT_LOCK = threading.Lock()
_PILLOW_INITIALIZED = False

_WarningFilter = tuple[
    str,
    re.Pattern[str] | None,
    type[Warning] | tuple[type[Warning], ...],
    re.Pattern[str] | None,
    int,
]
class _ShowWarning(Protocol):
    def __call__(
        self,
        message: Warning | str,
        category: type[Warning],
        filename: str,
        lineno: int,
        file: TextIO | None = ...,
        line: str | None = ...,
    ) -> None: ...


_ShowWarnMessage = Callable[[warnings.WarningMessage], None]
_WarningsSavedState = tuple[list[_WarningFilter], _ShowWarning, _ShowWarnMessage]


class _PrivateWarnings(Protocol):
    """Attributs privés de CPython utilisés par la capture par thread."""

    _showwarning_orig: _ShowWarning
    _showwarnmsg_impl: _ShowWarnMessage

    def _filters_mutated(self) -> None: ...


_PRIVATE_WARNINGS = cast(_PrivateWarnings, warnings)

_WARN_LOCK = threading.Lock()
_WARN_REFCOUNT = 0
_WARN_SAVED: _WarningsSavedState | None = None
_WARN_BY_THREAD: dict[int, list[warnings.WarningMessage]] = {}


def _ensure_pillow_initialized() -> None:
    """Initialise tous les plugins Pillow une seule fois sous verrou."""
    global _PILLOW_INITIALIZED
    if _PILLOW_INITIALIZED:
        return
    with _PILLOW_INIT_LOCK:
        if not _PILLOW_INITIALIZED:
            Image.init()
            _PILLOW_INITIALIZED = True


def _dispatch_bomb_warning(msg: warnings.WarningMessage) -> None:
    if issubclass(msg.category, Image.DecompressionBombWarning):
        bucket = _WARN_BY_THREAD.get(threading.get_ident())
        if bucket is not None:
            bucket.append(msg)
            return
    saved = _WARN_SAVED
    if saved is not None:
        _, orig_sw, orig_impl = saved
        if orig_sw is not _PRIVATE_WARNINGS._showwarning_orig and callable(orig_sw):
            orig_sw(msg.message, msg.category, msg.filename, msg.lineno, msg.file, msg.line)
            return
        if callable(orig_impl):
            orig_impl(msg)


@contextlib.contextmanager
def _capture_decompression_bomb_warnings() -> Iterator[list[warnings.WarningMessage]]:
    """Capture ``DecompressionBombWarning`` par thread sans bloquer ni corrompre ``warnings``."""
    global _WARN_REFCOUNT, _WARN_SAVED
    tid = threading.get_ident()
    bucket: list[warnings.WarningMessage] = []
    with _WARN_LOCK:
        _WARN_BY_THREAD[tid] = bucket
        if _WARN_REFCOUNT == 0:
            _WARN_SAVED = (
                cast(list[_WarningFilter], warnings.filters[:]),
                warnings.showwarning,
                _PRIVATE_WARNINGS._showwarnmsg_impl,
            )
            warnings.filters = [
                ("always", None, Image.DecompressionBombWarning, None, 0),
                *warnings.filters,
            ]
            _PRIVATE_WARNINGS._filters_mutated()
            _PRIVATE_WARNINGS._showwarnmsg_impl = _dispatch_bomb_warning
            warnings.showwarning = _PRIVATE_WARNINGS._showwarning_orig
        _WARN_REFCOUNT += 1
    try:
        yield bucket
    finally:
        with _WARN_LOCK:
            _WARN_BY_THREAD.pop(tid, None)
            _WARN_REFCOUNT -= 1
            if _WARN_REFCOUNT == 0 and _WARN_SAVED is not None:
                orig_filters, orig_sw, orig_impl = _WARN_SAVED
                warnings.filters = orig_filters
                _PRIVATE_WARNINGS._filters_mutated()
                warnings.showwarning = orig_sw
                _PRIVATE_WARNINGS._showwarnmsg_impl = orig_impl
                _WARN_SAVED = None


def _open_path_for_pillow(path: Path) -> Path:
    """Applique le préfixe long-path Windows uniquement à partir de 248 caractères."""
    if sys.platform != "win32":
        return path
    raw = os.fspath(path)
    if raw.startswith("//?/"):
        raw = "\\\\?\\" + raw[4:].replace("/", "\\")
    if raw.startswith("\\\\?\\"):
        return Path(raw)
    abs_text = os.path.abspath(raw)
    if abs_text.startswith("\\\\?\\"):
        return Path(abs_text)
    if len(abs_text) >= _LONG_PATH_THRESHOLD:
        if abs_text.startswith("\\\\"):
            return Path("\\\\?\\UNC\\" + abs_text[2:])
        return Path("\\\\?\\" + abs_text)
    return path


@dataclass(frozen=True, slots=True)
class PillowReadResult:
    """Résultat du contrôle de lecture Pillow d'une photographie."""

    format: str | None
    width: int | None
    height: int | None
    #: Vrai si le contrôle de lecture (``read_check_mode``) a réussi
    #: (pixels décodés hors mode ``"header"``, en-tête vérifié en mode ``"header"``).
    decoded: bool
    #: Cause courte de l'échec ; ``None`` si succès.
    error: str | None
    #: Vrai si une alerte DecompressionBombWarning a été émise pendant la lecture.
    bomb_warning: bool


@dataclass(frozen=True, slots=True)
class BudgetMetrics:
    """Instantané cohérent de l'instrumentation de ``DecodeMemoryBudget``."""

    active_count: int
    peak_active_count: int
    over_budget_alone_events: int


def read_image(
    path: Path,
    read_check_mode: str = "full",
    budget: DecodeMemoryBudget | None = None,
    draft: bool = True,
) -> PillowReadResult:
    """Lit format, dimensions et contrôle de décodage d'une image.

    ``read_check_mode`` : ``"header"`` vérifie le fichier via ``verify()`` sans
    décoder les pixels ; toute autre valeur (par défaut ``"full"``) effectue le
    décodage via ``load()``.

    ``draft`` : hors mode ``"header"``, décode les formats de ``_DRAFT_FORMATS``
    (JPEG et MPO) à échelle réduite (jusqu'à 1/8) via ``Image.draft()`` ;
    ``False`` force le décodage à pleine taille.

    Hors mode ``"header"``, le décodage est borné par le budget mémoire pondéré
    quand ``budget`` est fourni : l'estimation (dimensions réelles x octets x
    marge) est réservée avant ``load()`` et libérée dans un bloc ``finally``.
    """
    try:
        target = Path(path)
    except Exception as exc:  # noqa: BLE001 — isolé par fichier
        return _failed_result(_short_error(exc))

    if read_check_mode not in ("full", "header"):
        LOGGER.warning(
            "read_check_mode non reconnu (%r) pour %s : repli vers 'full'",
            read_check_mode,
            target.name,
        )

    last_error: str | None = None
    for attempt in range(1, LOCK_RETRIES + 1):
        try:
            return _read_once(target, read_check_mode, budget, draft)
        except PermissionError:
            last_error = "fichier verrouillé ou inaccessible"
            if attempt < LOCK_RETRIES:
                time.sleep(LOCK_RETRY_DELAY_S)
        except OSError as exc:
            if isinstance(exc, (FileNotFoundError, NotADirectoryError, IsADirectoryError)):
                # Fichier disparu ou chemin non ouvrable comme fichier : inutile de réessayer.
                return _failed_result(f"erreur d'accès : {exc.__class__.__name__}")
            winerr = getattr(exc, "winerror", None)
            if exc.errno is None and winerr is None:
                # Erreur de CONTENU levée par Pillow (tronqué, non reconnu…) : définitive.
                return _failed_result(_short_error(exc, target))
            access_error = _format_os_access_error(exc)
            if exc.errno in _NON_RETRYABLE_ERRNOS:
                return _failed_result(access_error)
            # Erreur système potentiellement transitoire (verrouillage, I/O, interruption).
            last_error = access_error
            if attempt < LOCK_RETRIES:
                time.sleep(LOCK_RETRY_DELAY_S)
        except Exception as exc:  # noqa: BLE001 — isolé par fichier
            return _failed_result(_short_error(exc, target))
    return _failed_result(last_error)


def _failed_result(error: str | None) -> PillowReadResult:
    return PillowReadResult(
        format=None, width=None, height=None, decoded=False, error=error, bomb_warning=False
    )


def _format_os_access_error(exc: OSError) -> str:
    if exc.errno is not None:
        try:
            reason = os.strerror(exc.errno)
        except ValueError:
            reason = ""
        if reason:
            return f"erreur d'accès : {exc.__class__.__name__} (errno={exc.errno}: {reason})"[:_MAX_ERROR_LENGTH]
        return f"erreur d'accès : {exc.__class__.__name__} (errno={exc.errno})"[:_MAX_ERROR_LENGTH]
    return f"erreur d'accès : {exc.__class__.__name__}"


def _short_error(exc: Exception, path: Path | None = None) -> str:
    if isinstance(exc, UnidentifiedImageError):
        # Le message de Pillow contient le chemin complet du fichier : on l'omet
        # pour ne pas le propager dans les rapports.
        return "UnidentifiedImageError: format non reconnu ou fichier corrompu"
    raw = str(exc).strip()
    if not raw:
        return exc.__class__.__name__[:_MAX_ERROR_LENGTH]
    text = raw.splitlines()[0]
    if path is not None:
        secrets: set[str] = {str(path), str(path.parent)}
        ext_path = _open_path_for_pillow(path)
        secrets.add(str(ext_path))
        secrets.add(str(ext_path.parent))
        try:
            resolved = path.resolve()
            secrets.add(str(resolved))
            secrets.add(str(resolved.parent))
        except OSError:
            resolved = None
        full_forms = {str(path), str(ext_path)}
        if resolved is not None:
            full_forms.add(str(resolved))
        for secret in sorted(
            (
                s
                for s in secrets
                if s and s not in (".", "..") and s != path.name
            ),
            key=len,
            reverse=True,
        ):
            if secret in text:
                replacement = path.name if secret in full_forms else "<dossier>"
                text = text.replace(secret, replacement)
    return f"{exc.__class__.__name__}: {text}"[:_MAX_ERROR_LENGTH]


def _read_once(
    path: Path,
    read_check_mode: str,
    budget: DecodeMemoryBudget | None,
    draft: bool = True,
) -> PillowReadResult:
    _ensure_pillow_initialized()
    open_target = _open_path_for_pillow(path)
    with _capture_decompression_bomb_warnings() as caught:
        with Image.open(open_target) as image:
            # Format et dimensions lus AVANT verify() ou draft().
            fmt, size = image.format, image.size
            if read_check_mode == "header":
                image.verify()
            else:
                drafted = draft and fmt in _DRAFT_FORMATS
                if drafted:
                    image.draft(
                        "RGB",
                        (max(1, size[0] // _DRAFT_SCALE), max(1, size[1] // _DRAFT_SCALE)),
                    )
                if budget is not None:
                    # Estimation prudente sur la taille réellement décodée : après
                    # draft(), image.size est l'échelle négociée avec libjpeg.
                    decode_size = image.size
                    estimate = budget.estimate_bytes(decode_size[0], decode_size[1])
                    alone = budget.acquire(estimate)
                    try:
                        image.load()
                    finally:
                        budget.release(estimate, alone)
                else:
                    image.load()
                if not drafted:
                    # comportement d'origine : valeurs relues après le décodage
                    fmt, size = image.format, image.size
        bomb_warning = any(
            issubclass(w.category, Image.DecompressionBombWarning) for w in caught
        )
    if not size or len(size) != 2 or size[0] <= 0 or size[1] <= 0:
        raise ValueError(f"Dimensions d'image invalides : {size!r}")
    if bomb_warning:
        LOGGER.warning("DecompressionBombWarning pour %s : décodage poursuivi", path.name)
    return PillowReadResult(
        format=str(fmt).upper() if fmt else None,
        width=int(size[0]),
        height=int(size[1]),
        decoded=True,
        error=None,
        bomb_warning=bomb_warning,
    )


class DecodeMemoryBudget:
    """Budget mémoire pondéré des décodages simultanés.

    ``acquire(estimate)`` bloque jusqu'à ce que ``estimate`` octets soient
    disponibles dans le budget. Une estimation supérieure ou égale au budget
    total (``estimate >= max_bytes``) attend de détenir le budget entier : le
    fichier est traité seul, avec un avertissement journalisé, et bénéficie
    d'une priorité anti-famine vis-à-vis des tâches suivantes.
    """

    def __init__(self, max_bytes: int) -> None:
        if isinstance(max_bytes, bool):
            raise TypeError(f"max_bytes doit être un entier, reçu {type(max_bytes).__name__}")
        raw_max = int(max_bytes)
        if raw_max < 1:
            LOGGER.warning(
                "DecodeMemoryBudget(%d) inférieur à 1 octet : borné à 1 octet",
                raw_max,
            )
        self._max_bytes = max(1, raw_max)
        self._available = self._max_bytes
        self._cond = threading.Condition()
        self._waiting_alone = 0
        self._alone_active = False
        #: Instrumentation : décodages simultanés observés.
        self.active_count = 0
        self.peak_active_count = 0
        self.over_budget_alone_events = 0

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    def metrics(self) -> BudgetMetrics:
        """Retourne un instantané cohérent des compteurs sous verrou."""
        with self._cond:
            return BudgetMetrics(
                active_count=self.active_count,
                peak_active_count=self.peak_active_count,
                over_budget_alone_events=self.over_budget_alone_events,
            )

    @staticmethod
    def estimate_bytes(width: int | None, height: int | None) -> int:
        """Estimation de la mémoire décodée : pixels x octets x marge de sécurité."""
        if width is None or height is None or width <= 0 or height <= 0:
            return 0
        return int(width) * int(height) * _ESTIMATED_BYTES_PER_PIXEL * _MEMORY_SAFETY_FACTOR

    def acquire(self, estimate: int) -> bool:
        """Réserve ``estimate`` octets ; Vrai si traité seul (``estimate >= max_bytes``)."""
        if isinstance(estimate, bool) or not isinstance(estimate, int) or estimate < 0:
            raise ValueError(f"estimate doit être un entier >= 0, reçu {estimate!r}")
        alone = estimate >= self._max_bytes
        with self._cond:
            if alone:
                acquired = False
                self._waiting_alone += 1
                try:
                    while self.active_count > 0 or self._available < self._max_bytes:
                        self._cond.wait()
                    self._alone_active = True
                    self._available = 0
                    self.over_budget_alone_events += 1
                    LOGGER.warning(
                        "Image dépassant seule le budget mémoire (%d octets estimés) : "
                        "traitée sans concurrence",
                        estimate,
                    )
                    acquired = True
                finally:
                    self._waiting_alone -= 1
                    if not acquired:
                        self._cond.notify_all()
            else:
                while (
                    self._alone_active
                    or self._waiting_alone > 0
                    or self._available < estimate
                ):
                    self._cond.wait()
                self._available -= estimate
            self.active_count += 1
            self.peak_active_count = max(self.peak_active_count, self.active_count)
            return alone

    def release(self, estimate: int, alone: bool = False) -> None:
        if isinstance(estimate, bool) or not isinstance(estimate, int) or estimate < 0:
            raise ValueError(f"estimate doit être un entier >= 0, reçu {estimate!r}")
        with self._cond:
            if self.active_count <= 0:
                raise RuntimeError("release() appelé sans acquire() actif")
            if alone:
                if not self._alone_active or self.active_count != 1:
                    raise RuntimeError("release(alone=True) incohérent avec l'état courant du budget")
                self._alone_active = False
                self._available = self._max_bytes
            else:
                if self._alone_active:
                    raise RuntimeError("release(alone=False) interdit pendant un traitement exclusif")
                self._available = min(self._max_bytes, self._available + estimate)
            self.active_count -= 1
            self._cond.notify_all()


def configure_pillow_limits(max_image_pixels: int | None) -> None:
    """Applique ``analysis.max_image_pixels`` et journalise la valeur effective."""
    if max_image_pixels is None:
        Image.MAX_IMAGE_PIXELS = None
        LOGGER.warning(
            "Protection Pillow contre les images démesurées explicitement désactivée "
            "(analysis.max_image_pixels = null)"
        )
        return
    if isinstance(max_image_pixels, bool) or not isinstance(max_image_pixels, int):
        raise TypeError(
            f"analysis.max_image_pixels doit être int ou None, reçu {type(max_image_pixels).__name__}"
        )
    if max_image_pixels <= 0:
        raise ValueError(
            f"analysis.max_image_pixels doit être strictement positif, reçu {max_image_pixels}"
        )
    Image.MAX_IMAGE_PIXELS = max_image_pixels
    LOGGER.info("Image.MAX_IMAGE_PIXELS fixé à %d", max_image_pixels)