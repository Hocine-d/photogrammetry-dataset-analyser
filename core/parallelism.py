"""Capacité machine et parallélisme borné génériques (sans Qt ni dépendance ``services``).

Ce module dimensionne les pools de workers à l'exécution sur n'importe quelle
machine (cœurs physiques, threads logiques réellement disponibles via l'affinité
du processus, RAM disponible), sans valeur matérielle codée en dur propre à une
machine donnée. Les fonctions de calcul de :class:`WorkerPlan` acceptent une
:class:`MachineCapacity` injectée pour rester 100 % testables.

Rappel d'architecture : ces pools sont internes à une seule étape métier exécutée
dans le ``QThread`` unique du ``WorkerCoordinator``. Ils ne partagent aucun état
modifiable avec l'interface et respectent l'annulation coopérative.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

_T = TypeVar("_T")
_R = TypeVar("_R")

_MIB = 1024 * 1024
_DEFAULT_DECODE_MEMORY_MB = 2048
_MIN_DECODE_BUDGET_BYTES = 256 * _MIB
_EXIF_PROCESS_MEMORY_BUDGET_BYTES = 250 * _MIB

_HARD_CAP_IO_WORKERS = 128
_HARD_CAP_EXIF_WORKERS = 32
_HARD_CAP_PILLOW_WORKERS = 256
_HARD_CAP_STRIP_WORKERS = 32

#: Période (s) de vérification de l'annulation pendant l'attente des tâches.
CANCEL_POLL_SECONDS = 0.2

_MISSING = object()


@dataclass(frozen=True, slots=True)
class MachineCapacity:
    """Capacités matérielles utiles mesurées sur la machine hôte."""

    logical_cpus: int
    physical_cores: int
    ram_available_bytes: int | None = None
    ram_total_bytes: int | None = None

    def __post_init__(self) -> None:
        if self.logical_cpus < 1 or self.physical_cores < 1:
            raise ValueError("logical_cpus et physical_cores doivent valoir au moins 1.")


@dataclass(frozen=True, slots=True)
class WorkerPlan:
    """Dimensionnement résolu des pools par type de charge."""

    io_workers: int
    exif_workers: int
    pillow_workers: int
    strip_workers: int
    decode_budget_bytes: int


def _positive_int_or_none(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} invalide : {value!r} (entier >= 1 ou None attendu)")
    return int(value)


def resolve_positive_workers(value: Any, name: str) -> int:
    """Valide un nombre de workers strictement positif (rejette ``bool``)."""
    resolved = _positive_int_or_none(value, name)
    if resolved is None:
        raise ValueError(f"{name} ne peut pas valoir None ici")
    return resolved


# -- détection matérielle bas niveau (aucune DLL chargée à l'import) ----------


def _read_windows_memory() -> tuple[int | None, int | None]:
    if sys.platform != "win32":
        return None, None
    import ctypes

    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_uint32),
            ("dwMemoryLoad", ctypes.c_uint32),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        fn = k32.GlobalMemoryStatusEx
        fn.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]
        fn.restype = ctypes.c_int
        stat = _MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if fn(ctypes.byref(stat)):
            total = int(stat.ullTotalPhys) or None
            avail = int(stat.ullAvailPhys) or None
            return total, avail
    except Exception:  # noqa: BLE001 — meilleur effort, repli None
        pass
    return None, None


def _read_posix_memory() -> tuple[int | None, int | None]:
    if not hasattr(os, "sysconf"):
        return None, None
    try:
        page_size = int(os.sysconf("SC_PAGE_SIZE"))
        phys_pages = int(os.sysconf("SC_PHYS_PAGES"))
        total = page_size * phys_pages if page_size > 0 and phys_pages > 0 else None
        avail = None
        sysconf_names: Mapping[str, Any] = getattr(os, "sysconf_names", {})
        if "SC_AVPHYS_PAGES" in sysconf_names:
            avail_pages = int(os.sysconf("SC_AVPHYS_PAGES"))
            if page_size > 0 and avail_pages > 0:
                avail = page_size * avail_pages
        return total, avail
    except (OSError, ValueError, OverflowError):
        return None, None


def _logical_cpu_affinity_count() -> int:
    process_cpu_count = getattr(os, "process_cpu_count", None)
    if callable(process_cpu_count):
        try:
            count = process_cpu_count()
            if isinstance(count, int) and count > 0:
                return count
        except Exception:  # noqa: BLE001
            pass
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            k32.GetProcessAffinityMask.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_size_t),
            ]
            k32.GetProcessAffinityMask.restype = wintypes.BOOL
            proc_mask = ctypes.c_size_t(0)
            sys_mask = ctypes.c_size_t(0)
            if k32.GetProcessAffinityMask(
                k32.GetCurrentProcess(), ctypes.byref(proc_mask), ctypes.byref(sys_mask)
            ):
                bits = proc_mask.value.bit_count()
                if bits > 0:
                    return bits
        except Exception:  # noqa: BLE001
            pass
    sched_getaffinity = getattr(os, "sched_getaffinity", None)
    if callable(sched_getaffinity):
        try:
            count = len(sched_getaffinity(0))
            if count > 0:
                return count
        except OSError:
            pass
    return os.cpu_count() or 1


def _physical_core_count(logical_fallback: int) -> int:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class _GROUP_AFFINITY(ctypes.Structure):
            _fields_ = [
                ("Mask", ctypes.c_size_t),
                ("Group", ctypes.c_ushort),
                ("Reserved", ctypes.c_ushort * 3),
            ]

        class _PROCESSOR_RELATIONSHIP(ctypes.Structure):
            _fields_ = [
                ("Flags", ctypes.c_ubyte),
                ("EfficiencyClass", ctypes.c_ubyte),
                ("Reserved", ctypes.c_ubyte * 20),
                ("GroupCount", ctypes.c_ushort),
                ("GroupMask", _GROUP_AFFINITY * 1),
            ]

        class _SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX(ctypes.Structure):
            _fields_ = [
                ("Relationship", ctypes.c_int),
                ("Size", ctypes.c_uint32),
                ("Processor", _PROCESSOR_RELATIONSHIP),
            ]

        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            fn = k32.GetLogicalProcessorInformationEx
            fn.argtypes = [ctypes.c_int, wintypes.LPVOID, ctypes.POINTER(wintypes.DWORD)]
            fn.restype = wintypes.BOOL

            length = wintypes.DWORD(0)
            fn(0, None, ctypes.byref(length))  # 0 = RelationProcessorCore
            size = int(length.value)
            if size > 0:
                buf = ctypes.create_string_buffer(size)
                if fn(0, buf, ctypes.byref(length)):
                    total = min(size, int(length.value))
                    cores = 0
                    threads = 0
                    stride = ctypes.sizeof(_GROUP_AFFINITY)
                    fixed_overhead = (
                        ctypes.sizeof(_SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX)
                        - ctypes.sizeof(_GROUP_AFFINITY)
                    )
                    offset = 0
                    while offset + 8 <= total:
                        addr = ctypes.addressof(buf) + offset
                        rel = ctypes.c_int.from_address(addr).value
                        rec_size = ctypes.c_uint32.from_address(addr + 4).value
                        if rec_size < 8 or offset + rec_size > total:
                            break
                        if rel == 0:
                            rec_ptr = ctypes.cast(
                                ctypes.c_void_p(addr),
                                ctypes.POINTER(_SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX),
                            )
                            proc = rec_ptr.contents.Processor
                            group_count = int(proc.GroupCount)
                            needed = fixed_overhead + group_count * stride
                            if 1 <= group_count <= 64 and needed <= rec_size:
                                cores += 1
                                mask_ptr = ctypes.cast(
                                    proc.GroupMask, ctypes.POINTER(_GROUP_AFFINITY)
                                )
                                for g in range(group_count):
                                    threads += int(mask_ptr[g].Mask).bit_count()
                        offset += rec_size
                    if cores > 0 and threads >= cores:
                        return cores
        except Exception:  # noqa: BLE001
            pass
    if logical_fallback >= 4:
        return max(1, logical_fallback // 2)
    return logical_fallback


def detect_capacity() -> MachineCapacity:
    """Mesure la capacité matérielle réellement accessible au processus."""
    logical = _logical_cpu_affinity_count()
    physical = _physical_core_count(logical)
    if sys.platform == "win32":
        total_ram, avail_ram = _read_windows_memory()
    else:
        total_ram, avail_ram = _read_posix_memory()
    return MachineCapacity(
        logical_cpus=logical,
        physical_cores=physical,
        ram_available_bytes=avail_ram,
        ram_total_bytes=total_ram,
    )


# -- dimensionnement par type de charge --------------------------------------


def resolve_max_workers_limit(analysis_cfg: Mapping[str, Any]) -> int | None:
    """Retourne le plafond ``analysis.max_workers`` explicite (``None`` si auto)."""
    return _positive_int_or_none(analysis_cfg.get("max_workers"), "analysis.max_workers")


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def resolve_worker_plan(
    config: Mapping[str, Any] | None,
    capacity: MachineCapacity | None = None,
) -> WorkerPlan:
    """Calcule le dimensionnement des pools à partir de la configuration et de la machine.

    ``None`` (automatique) dimensionne selon les cœurs physiques, les threads
    logiques disponibles et la RAM disponible ; une valeur entière fournie par
    l'utilisateur est respectée comme plafond (ou valeur explicite du pool
    concerné), avec un plafond de sécurité anti-faute de frappe.
    """
    cfg: Mapping[str, Any] = config if isinstance(config, Mapping) else {}
    raw_analysis = cfg.get("analysis")
    analysis_cfg: Mapping[str, Any] = (
        raw_analysis if isinstance(raw_analysis, Mapping) else {}
    )
    raw_exif = cfg.get("exiftool")
    exif_cfg: Mapping[str, Any] = raw_exif if isinstance(raw_exif, Mapping) else {}

    cap = capacity if capacity is not None else detect_capacity()
    logical = max(1, cap.logical_cpus)
    physical = max(1, cap.physical_cores)

    max_workers_limit = resolve_max_workers_limit(analysis_cfg)
    io_override = _positive_int_or_none(analysis_cfg.get("io_workers"), "analysis.io_workers")
    exif_read_override = _positive_int_or_none(exif_cfg.get("read_workers"), "exiftool.read_workers")
    exif_write_override = _positive_int_or_none(exif_cfg.get("write_workers"), "exiftool.write_workers")

    # 1. Pool I/O fichiers (latence disque / réseau, petits volumes lus).
    io_base = _clamp(2 * logical, 4, 32)
    io_workers = io_override if io_override is not None else io_base
    if max_workers_limit is not None:
        io_workers = min(io_workers, max_workers_limit)
    io_workers = _clamp(io_workers, 1, _HARD_CAP_IO_WORKERS)

    # 2. Pool ExifTool en lecture : mélange Perl mono-cœur, I/O disque et IPC.
    # Des processus au nombre des threads logiques disponibles saturant les cœurs
    # sans laisser tourner le pipeline à vide pendant l'I/O (mesuré plus rapide
    # que physical - 1), bornés par la RAM disponible (~250 Mo/processus Perl).
    exif_auto = max(1, min(_HARD_CAP_EXIF_WORKERS, logical))
    ram_cap: int | None = None
    if cap.ram_available_bytes is not None and cap.ram_available_bytes > 0:
        ram_cap = max(
            1,
            int(cap.ram_available_bytes * 0.25 // _EXIF_PROCESS_MEMORY_BUDGET_BYTES),
        )
    if exif_read_override is not None:
        exif_workers = exif_read_override
    else:
        exif_workers = exif_auto
        if ram_cap is not None:
            exif_workers = min(exif_workers, ram_cap)
    if max_workers_limit is not None:
        exif_workers = min(exif_workers, max_workers_limit)
    exif_workers = _clamp(exif_workers, 1, _HARD_CAP_EXIF_WORKERS)

    # 3. Pool Pillow (décodage C libérant le GIL, borné par DecodeMemoryBudget).
    if max_workers_limit is not None:
        pillow_workers = max_workers_limit
    else:
        pillow_workers = min(64, logical)
    pillow_workers = _clamp(pillow_workers, 1, _HARD_CAP_PILLOW_WORKERS)

    # 4. Pool édition EXIF (écritures + relectures sur -stay_open).
    strip_base = max(1, min(4, physical // 2))
    strip_workers = exif_write_override if exif_write_override is not None else strip_base
    if max_workers_limit is not None:
        strip_workers = min(strip_workers, max_workers_limit)
    strip_workers = _clamp(strip_workers, 1, _HARD_CAP_STRIP_WORKERS)

    # 5. Budget mémoire de décodage (plafond utilisateur ∩ plafond RAM disponible).
    raw_mb = analysis_cfg.get("max_decode_memory_mb", _DEFAULT_DECODE_MEMORY_MB)
    if isinstance(raw_mb, bool) or not isinstance(raw_mb, int) or raw_mb < 1:
        raise ValueError(f"analysis.max_decode_memory_mb invalide : {raw_mb!r}")
    user_budget_bytes = int(raw_mb) * _MIB
    if cap.ram_available_bytes is not None and cap.ram_available_bytes > 0:
        ram_budget = max(_MIN_DECODE_BUDGET_BYTES, int(cap.ram_available_bytes * 0.30))
        decode_budget_bytes = min(user_budget_bytes, ram_budget)
    else:
        decode_budget_bytes = user_budget_bytes

    return WorkerPlan(
        io_workers=io_workers,
        exif_workers=exif_workers,
        pillow_workers=pillow_workers,
        strip_workers=strip_workers,
        decode_budget_bytes=decode_budget_bytes,
    )


# -- exécution parallèle bornée en mémoire et annulable -----------------------


@dataclass(frozen=True, slots=True)
class BoundedMapResult(Generic[_R]):
    """Résultats terminés dans l'ordre d'entrée (sans les non-commencés annulés)."""

    items: tuple[_R, ...]
    cancelled: bool = False


def map_bounded_ordered(
    fn: Callable[[_T], _R],
    items: Sequence[_T],
    *,
    max_workers: int,
    cancel_check: Callable[[], bool] | None = None,
    window_factor: int = 2,
    on_complete: Callable[[_R], None] | None = None,
) -> BoundedMapResult[_R]:
    """Exécute ``fn`` en parallèle avec une fenêtre de soumission bornée.

    - au plus ``max(2, window_factor * max_workers)`` tâches non terminées sont
      en vol à un instant donné (jamais ``len(items)`` futures en mémoire) ;
    - ``on_complete(result)`` est appelé séquentiellement sur le thread appelant ;
    - si ``cancel_check()`` devient vrai : aucun nouvel item n'est soumis, les
      tâches non démarrées sont annulées et les tâches déjà en cours se terminent
      (leurs résultats sont collectés) ; ``cancelled=True`` est retourné.
    """
    total = len(items)
    workers = resolve_positive_workers(max_workers, "max_workers")
    if total == 0:
        return BoundedMapResult((), False)
    if cancel_check is not None and cancel_check():
        return BoundedMapResult((), True)

    effective_workers = min(workers, total)
    window = max(effective_workers, max(1, int(window_factor)) * effective_workers)
    window = max(2, window)
    slots: list[Any] = [_MISSING] * total

    pending: dict[Future[_R], int] = {}
    next_index = 0
    cancelled = False

    with ThreadPoolExecutor(
        max_workers=effective_workers, thread_name_prefix="pdfa-io"
    ) as pool:
        while next_index < total or pending:
            while not cancelled and next_index < total and len(pending) < window:
                if cancel_check is not None and cancel_check():
                    cancelled = True
                    break
                current = next_index
                next_index += 1
                pending[pool.submit(fn, items[current])] = current

            if cancelled:
                for future in list(pending):
                    if future.cancel():
                        del pending[future]
            if not pending:
                break

            done, _ = wait(
                pending, timeout=CANCEL_POLL_SECONDS, return_when=FIRST_COMPLETED
            )
            for future in done:
                index = pending.pop(future)
                result = future.result()
                slots[index] = result
                if on_complete is not None:
                    on_complete(result)
            if not cancelled and cancel_check is not None and cancel_check():
                cancelled = True

    return BoundedMapResult(
        tuple(value for value in slots if value is not _MISSING),
        cancelled=cancelled,
    )
