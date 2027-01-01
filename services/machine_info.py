"""Informations matérielles de la machine hôte utiles à la photogrammétrie.

Module **sans Qt**, utilisable indépendamment de l'interface :
- informations système (CPU, cœurs/threads, RAM, OS, espace disque) lues en
  quelques millisecondes via la stdlib et ``ctypes`` (aucune dépendance externe
  comme ``psutil``), sans PowerShell ni WMI ;
- adaptateurs graphiques présents lus via SetupAPI ``DIGCF_PRESENT`` (sans les
  entrées fantômes du registre) et mémoire 64 bits ``HardwareInformation.qwMemorySize``
  du registre pilote (sans le plafond 32 bits de WMI ``AdapterRAM``) ;
- configuration GPU réellement vue par Metashape (``enumGPUDevices``,
  ``gpu_mask``, ``cpu_enable``) obtenue par un script Python temporaire exécuté
  via ``metashape.exe -r`` hors dataset, en lecture seule, avec timeout,
  annulation externe et nettoyage garanti du script temporaire.

Hors Windows (``sys.platform != "win32"``), aucune DLL Windows n'est chargée :
les collecteurs Windows retournent ``None`` / ``()`` proprement.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import logging
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from rules.messages import NBSP, fr_volume
from services import metashape_launcher

if sys.platform == "win32":  # pragma: no cover - Windows uniquement
    import winreg
else:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

LOGGER = logging.getLogger(__name__)

PROBE_SUMMARY_PREFIX = "__PDFA_HWINFO__:"
DEFAULT_PROBE_TIMEOUT_SECONDS = 45.0
PROBE_POLL_SECONDS = 0.1
PROBE_KILL_GRACE_SECONDS = 3.0

_MIB = 1024**2
_GIB = 1024**3
_TIB = 1024**4

_RELATION_PROCESSOR_CORE = 0
_REG_SZ = 1
_REG_EXPAND_SZ = 2
_SPDRP_DEVICEDESC = 0
_SPDRP_DRIVER = 9
_DIGCF_PRESENT = 0x00000002
_DISPLAY_CLASS_GUID_DATA = (0x4D36E968, 0xE325, 0x11CE)
_DISPLAY_CLASS_GUID_TAIL = (0xBF, 0xC1, 0x08, 0x00, 0x2B, 0xE1, 0x03, 0x18)

_MAX_GPU_GROUPS_SHOWN = 2
_MAX_STREAM_PART_CHARS = 1024 * 1024
_CPUID_PATTERN = re.compile(r"\bFamily\s+\d+\s+Model\s+\d+\b", re.IGNORECASE)
_CORE_TOKEN_PATTERN = re.compile(r"\b\d+-Core\b", re.IGNORECASE)
_TRADEMARK_DIGIT_PATTERN = re.compile(r"\s*\((?:R|TM)\)(?=\s*\d)", re.IGNORECASE)
_TRADEMARK_PATTERN = re.compile(r"\s*\((?:R|TM)\)\s*", re.IGNORECASE)
_CLOCK_PATTERN = re.compile(r"\s*@\s*[\d.,]+\s*GHz\s*$", re.IGNORECASE)
_TRAILING_ROLE_PATTERN = re.compile(r"\s+(?:CPU|Processor)\s*$", re.IGNORECASE)
_BARE_ARCH_LABELS = frozenset(
    {
        "x86_64",
        "amd64",
        "x64",
        "arm64",
        "aarch64",
        "i386",
        "i486",
        "i586",
        "i686",
        "x86",
        "arm",
    }
)
_VIRTUAL_GPU_MARKERS = (
    "microsoft basic display",
    "microsoft remote display",
    "remote desktop",
    "indirect display",
    "rdpudd",
    "iddsample",
    "usbmmidd",
    "parsec",
    "spacedesk",
    "displaylink",
    "citrix",
    "vmware svga",
    "virtualbox graphics",
    "hyper-v video",
    "aspeed",
)

# Script exécuté par ``metashape.exe -r`` (syntaxe compatible Python 3.8+).
# Lecture seule : ne modifie ni ``gpu_mask`` ni ``cpu_enable`` et ne crée aucun document.
_METASHAPE_GPU_SCRIPT = (
    "import json\n"
    "\n"
    "payload = {'gpus': [], 'gpu_mask': None, 'cpu_enable': None, 'error': None}\n"
    "try:\n"
    "    import Metashape\n"
    "except Exception as exc:\n"
    "    Metashape = None\n"
    "    payload['error'] = 'import Metashape : ' + (str(exc) or type(exc).__name__)\n"
    "\n"
    "app = getattr(Metashape, 'app', None) if Metashape is not None else None\n"
    "if Metashape is not None and app is None:\n"
    "    payload['error'] = 'Metashape.app indisponible'\n"
    "if app is not None and payload['error'] is None:\n"
    "    try:\n"
    "        raw = app.enumGPUDevices()\n"
    "        items = []\n"
    "        for dev in raw or []:\n"
    "            if isinstance(dev, dict):\n"
    "                item = {}\n"
    "                for key in ('name', 'mem_size', 'memory_bytes', 'compute_units', 'clock', 'vendor'):\n"
    "                    if key in dev:\n"
    "                        item[key] = dev.get(key)\n"
    "                items.append(item)\n"
    "            else:\n"
    "                items.append({'name': str(dev)})\n"
    "        payload['gpus'] = items\n"
    "    except Exception as exc:\n"
    "        payload['error'] = 'enumGPUDevices : ' + (str(exc) or type(exc).__name__)\n"
    "    try:\n"
    "        mask = app.gpu_mask\n"
    "        payload['gpu_mask'] = int(mask) if not isinstance(mask, bool) else None\n"
    "    except Exception:\n"
    "        payload['gpu_mask'] = None\n"
    "    try:\n"
    "        val = getattr(app, 'cpu_enable', None)\n"
    "        payload['cpu_enable'] = bool(val) if val is not None else None\n"
    "    except Exception:\n"
    "        payload['cpu_enable'] = None\n"
    "\n"
    "try:\n"
    "    serialized = json.dumps(payload, ensure_ascii=True, default=str)\n"
    "except Exception as exc:\n"
    "    serialized = json.dumps(\n"
    "        {'gpus': [], 'gpu_mask': None, 'cpu_enable': None, 'error': 'json : ' + (str(exc) or type(exc).__name__)},\n"
    "        ensure_ascii=True,\n"
    "    )\n"
    "print('__PDFA_HWINFO__:' + serialized, flush=True)\n"
)


# ---------------------------------------------------------------------------
# Structures ctypes (déclarations pures, sans chargement de DLL à l'import).
# ---------------------------------------------------------------------------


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


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _SP_DEVINFO_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("ClassGuid", _GUID),
        ("DevInst", ctypes.c_uint32),
        ("Reserved", ctypes.c_size_t),
    ]


# ---------------------------------------------------------------------------
# Modèles gelés et immuables.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GpuInfo:
    """GPU telle que rapportée par Metashape ou par Windows (champs inconnus ``None``)."""

    name: str
    memory_bytes: int | None = None
    compute_units: int | None = None
    clock_mhz: int | None = None
    vendor: str = ""
    enabled: bool | None = None


@dataclass(frozen=True, slots=True)
class MetashapeGpuSnapshot:
    """Résultat de la sonde GPU Metashape (``available`` faux si repli ou annulation)."""

    gpus: tuple[GpuInfo, ...] = ()
    gpu_mask: int | None = None
    cpu_enable: bool | None = None
    error_note: str | None = None
    cancelled: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "gpus", tuple(self.gpus))

    @property
    def available(self) -> bool:
        """Vrai quand Metashape a fourni une réponse exploitable (même vide)."""
        return self.error_note is None and not self.cancelled


@dataclass(frozen=True, slots=True)
class MachineInfo:
    """Photographie immuable des informations de la machine hôte."""

    cpu_name: str | None
    cpu_name_raw: str
    physical_cores: int | None
    logical_threads: int | None
    ram_total_bytes: int | None
    ram_available_bytes: int | None
    os_label: str
    gpus: tuple[GpuInfo, ...] = ()
    gpu_source: str = "none"  # "metashape" | "os" | "none"
    gpu_mask: int | None = None
    cpu_enable: bool | None = None
    disk_free_bytes: int | None = None
    disk_total_bytes: int | None = None
    disk_anchor: str = ""
    temp_free_bytes: int | None = None
    notes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "gpus", tuple(self.gpus))
        object.__setattr__(self, "notes", tuple(self.notes))

    def with_metashape_snapshot(self, snapshot: MetashapeGpuSnapshot) -> MachineInfo:
        """Retourne une nouvelle instance enrichie (ou annotée) par la sonde Metashape."""
        if snapshot.available:
            return replace(
                self,
                gpus=snapshot.gpus,
                gpu_source="metashape",
                gpu_mask=snapshot.gpu_mask,
                cpu_enable=snapshot.cpu_enable,
            )
        if snapshot.cancelled or not snapshot.error_note:
            return self
        notes = self.notes
        if snapshot.error_note not in notes:
            notes = (*notes, snapshot.error_note)
        return replace(self, notes=notes)


@dataclass(frozen=True, slots=True)
class ProbeRunResult:
    """Issue brute de l'exécution headless de la sonde."""

    output: str = ""
    timed_out: bool = False
    cancelled: bool = False
    returncode: int | None = None
    error: str | None = None


# ---------------------------------------------------------------------------
# Conversions et formatage français (purs, sans I/O).
# ---------------------------------------------------------------------------


def _safe_int(value: object) -> int | None:
    """Convertit en ``int`` en excluant ``bool`` et valeurs non finies/non intégrales."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 30:
            return None
        try:
            return int(text, 10)
        except ValueError:
            return None
    return None


def _positive_or_none(value: object) -> int | None:
    val = _safe_int(value)
    return val if val is not None and val > 0 else None


def _non_negative_or_none(value: object) -> int | None:
    val = _safe_int(value)
    return val if val is not None and val >= 0 else None


def _fmt_decimal(value: float, decimals: int) -> str:
    """Virgule française, zéros décimaux superflus retirés, jamais ``-0``."""
    text = f"{value:.{decimals}f}"
    if decimals > 0:
        text = text.rstrip("0").rstrip(".")
    if text in ("-0", "-0,0"):
        text = "0"
    return text.replace(".", ",")


def _format_capacity_compact(
    nbytes: int | None,
    *,
    nominal_ram: bool = False,
    allow_zero: bool = False,
) -> str:
    """Taille courte pour la ligne (ex. ``16 Go``, ``6,2 Go``, ``21,9 Go``, ``1,8 To``)."""
    if nbytes is None or nbytes < 0 or (nbytes == 0 and not allow_zero):
        return ""
    if nbytes == 0:
        return f"0{NBSP}Go"
    if nbytes < _GIB:
        mib = nbytes / _MIB
        if mib < 1.0:
            return f"< 1{NBSP}Mo"
        mib_int = round(mib)
        if mib_int < 1024:
            return f"{mib_int}{NBSP}Mo"
    gib = nbytes / _GIB
    if gib < 1024.0:
        nearest = round(gib)
        tolerance = 0.03 if nominal_ram else 1e-6
        if nearest >= 1 and abs(gib - nearest) / nearest <= tolerance:
            if nearest >= 1024:
                return f"{_fmt_decimal(gib / 1024.0, 1)}{NBSP}To"
            return f"{nearest}{NBSP}Go"
        rounded_gib = round(gib, 1)
        if rounded_gib < 1024.0:
            return f"{_fmt_decimal(gib, 1)}{NBSP}Go"
    tib = gib / 1024.0
    return f"{_fmt_decimal(tib, 1)}{NBSP}To"


def _format_exact_or_unknown(nbytes: int | None, unknown_label: str = "non déterminée") -> str:
    if nbytes is None or nbytes < 0:
        return unknown_label
    return fr_volume(int(nbytes))


def clean_cpu_name(raw: str | None) -> str:
    """Nettoie un ``ProcessorNameString`` sans altérer le modèle (``Core Ultra``, ``Ryzen``…)."""
    if not isinstance(raw, str):
        return ""
    text = raw.split("\x00", 1)[0]
    text = _TRADEMARK_DIGIT_PATTERN.sub("", text)
    text = _TRADEMARK_PATTERN.sub(" ", text)
    text = _CLOCK_PATTERN.sub("", text.strip())
    text = _CORE_TOKEN_PATTERN.sub("", text)
    text = " ".join(text.split())
    candidate = _TRAILING_ROLE_PATTERN.sub("", text).strip(" -")
    if len(candidate.split()) >= 2 and candidate.casefold() not in {"virtual cpu", "virtual"}:
        text = candidate
    return text.strip(" -")


def _is_usable_cpu_label(candidate: object) -> bool:
    if not isinstance(candidate, str) or not candidate.strip():
        return False
    cleaned = " ".join(candidate.split())
    if cleaned.casefold() in _BARE_ARCH_LABELS:
        return False
    return not bool(_CPUID_PATTERN.search(cleaned))


# ---------------------------------------------------------------------------
# Lectures système Windows (gardées par ``sys.platform == "win32"``).
# ---------------------------------------------------------------------------


def _kernel32() -> Any:  # pragma: no cover - chargement dynamique Windows
    return ctypes.WinDLL("kernel32", use_last_error=True)


def _setupapi() -> Any:  # pragma: no cover - chargement dynamique Windows
    return ctypes.WinDLL("setupapi", use_last_error=True)


def _registry_read_access() -> int:
    """``KEY_READ`` en forçant la vue 64 bits sur Windows 64 bits quand disponible."""
    if winreg is None:
        return 0
    flags = winreg.KEY_READ
    wow64_64 = getattr(winreg, "KEY_WOW64_64KEY", 0)
    return flags | wow64_64 if wow64_64 else flags


def _open_registry_key(root: Any, subkey: str) -> Any:
    if winreg is None:
        raise OSError("winreg indisponible hors Windows")
    access = _registry_read_access()
    try:
        return winreg.OpenKey(root, subkey, 0, access)
    except OSError:
        return winreg.OpenKey(root, subkey, 0, winreg.KEY_READ)


def _read_cpu_names() -> tuple[str | None, str]:
    """Retourne ``(nom court, nom brut)`` du processeur, sans chaîne CPUID brute."""
    raw = ""
    if sys.platform == "win32" and winreg is not None:
        try:
            key_path = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
            with _open_registry_key(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
                value = winreg.QueryValueEx(key, "ProcessorNameString")[0]
            if isinstance(value, str):
                value = value.split("\x00", 1)[0]
                raw = " ".join(value.split())
        except OSError as exc:
            LOGGER.debug("Nom CPU registre illisible : %s", exc)
    if not raw:
        try:
            candidate = platform.processor()
        except Exception:  # noqa: BLE001 - plateformes diverses
            candidate = ""
        if _is_usable_cpu_label(candidate):
            raw = " ".join(str(candidate).split())
    if not raw or _CPUID_PATTERN.search(raw):
        return None, raw if _is_usable_cpu_label(raw) else ""
    cleaned = clean_cpu_name(raw) or raw
    return cleaned, raw


def _read_cpu_topology() -> tuple[int, int] | None:
    """Retourne ``(cœurs physiques, threads logiques)`` via ``GetLogicalProcessorInformationEx``.

    Traverse tous les *processor groups* (> 64 threads) et gère les CPU hybrides
    (P-cœurs avec SMT et E-cœurs sans SMT comptés chacun pour 1 cœur).
    """
    if sys.platform != "win32":
        return None
    from ctypes import wintypes

    try:
        k32 = _kernel32()
        fn = k32.GetLogicalProcessorInformationEx
        fn.argtypes = [ctypes.c_int, wintypes.LPVOID, ctypes.POINTER(wintypes.DWORD)]
        fn.restype = wintypes.BOOL

        length = wintypes.DWORD(0)
        fn(_RELATION_PROCESSOR_CORE, None, ctypes.byref(length))
        size = int(length.value)
        if size <= 0:
            return None
        buf = ctypes.create_string_buffer(size)
        if not fn(_RELATION_PROCESSOR_CORE, buf, ctypes.byref(length)):
            return None
        total = min(size, int(length.value))
        cores = 0
        threads = 0
        fixed_overhead = (
            8 + _PROCESSOR_RELATIONSHIP.GroupMask.offset
        )
        stride = ctypes.sizeof(_GROUP_AFFINITY)
        offset = 0
        while offset + 8 <= total:
            addr = ctypes.addressof(buf) + offset
            rel = ctypes.c_int.from_address(addr).value
            rec_size = ctypes.c_uint32.from_address(addr + 4).value
            if rec_size < 8 or offset + rec_size > total:
                break
            if rel == _RELATION_PROCESSOR_CORE:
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
                        mask = int(mask_ptr[g].Mask)
                        threads += mask.bit_count()
            offset += rec_size
        if cores <= 0 or threads < cores:
            return None
        return cores, threads
    except Exception as exc:  # noqa: BLE001 - ctypes peut lever diverses erreurs
        LOGGER.debug("Topologie CPU illisible : %s", exc)
        return None


def _read_memory_bytes() -> tuple[int | None, int | None]:
    """``(RAM physique totale utilisable, RAM disponible)`` en octets, ou ``(None, None)``."""
    if sys.platform == "win32":
        from ctypes import wintypes

        try:
            k32 = _kernel32()
            fn = k32.GlobalMemoryStatusEx
            fn.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]
            fn.restype = wintypes.BOOL
            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if fn(ctypes.byref(stat)):
                total = int(stat.ullTotalPhys)
                avail = int(stat.ullAvailPhys)
                return (
                    total if total > 0 else None,
                    avail if avail > 0 else None,
                )
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Lecture mémoire Windows impossible : %s", exc)
        return None, None
    if hasattr(os, "sysconf"):
        try:
            page_size = int(os.sysconf("SC_PAGE_SIZE"))
            phys_pages = int(os.sysconf("SC_PHYS_PAGES"))
            total = page_size * phys_pages if page_size > 0 and phys_pages > 0 else None
            avail = None
            if "SC_AVPHYS_PAGES" in os.sysconf_names:
                avail_pages = int(os.sysconf("SC_AVPHYS_PAGES"))
                if page_size > 0 and avail_pages > 0:
                    avail = page_size * avail_pages
            return total, avail
        except (OSError, ValueError, OverflowError):
            return None, None
    return None, None


def _os_label() -> str:
    machine = ""
    try:
        machine = platform.machine().upper()
    except Exception:  # noqa: BLE001
        machine = ""
    is_64 = sys.maxsize > 2**32 or machine in {"AMD64", "ARM64", "X86_64"}
    if sys.platform == "win32":
        machine_env = (
            os.environ.get("PROCESSOR_ARCHITEW6432")
            or os.environ.get("PROCESSOR_ARCHITECTURE")
            or ""
        ).upper()
        is_arm64 = machine == "ARM64" or machine_env == "ARM64"
        if is_arm64:
            is_64 = True
        arch_label = "ARM64 64 bits" if is_arm64 else ("64 bits" if is_64 else "32 bits")
        build = 0
        major = 0
        product_type = 1
        try:
            ver = sys.getwindowsversion()
            build = int(ver.build)
            major = int(ver.major)
            product_type = int(getattr(ver, "product_type", 1))
        except Exception:  # noqa: BLE001
            build = 0
            major = 0
            product_type = 1
        if product_type != 1 and major >= 10:
            if build >= 26100:
                name = "Windows Server 2025"
            elif build >= 20348:
                name = "Windows Server 2022"
            elif build >= 17763:
                name = "Windows Server 2019"
            elif build >= 14393:
                name = "Windows Server 2016"
            else:
                name = "Windows Server"
            return f"{name} {arch_label}"
        if build >= 22000:
            name = "Windows 11"
        elif build >= 10240:
            name = "Windows 10"
        elif major >= 6:
            name = f"Windows (build {build})" if build else "Windows"
        else:
            release = platform.release()
            name = f"Windows {release}" if release else "Windows"
        return f"{name} {arch_label}"
    arch_label = (
        "ARM64 64 bits"
        if machine in {"ARM64", "AARCH64"}
        else ("64 bits" if is_64 else "32 bits")
    )
    system = platform.system() or sys.platform
    release = platform.release()
    return f"{system} {release} {arch_label}".strip()


def _disk_usage_or_none(path: str) -> tuple[int | None, int | None]:
    """``(free, total)`` en octets, ou ``(None, None)`` si le volume est inaccessible."""
    try:
        usage = shutil.disk_usage(path)
    except OSError as exc:
        LOGGER.debug("Espace disque illisible sur %s : %s", path, exc)
        return None, None
    free = int(usage.free)
    total = int(usage.total)
    return (free if free >= 0 else None), (total if total > 0 else None)


def disk_anchor_for(path: Path | None) -> str:
    if path is None:
        return ""
    if not path.is_absolute():
        return ""
    anchor = str(path.anchor or "")
    raw = str(path)
    letter = ""
    if len(anchor) >= 2 and anchor[1] == ":" and anchor[0].isalpha():
        letter = anchor[0]
    elif (
        len(raw) >= 2
        and raw[1] == ":"
        and raw[0].isalpha()
        and (len(raw) == 2 or raw[2] in ("\\", "/"))
    ):
        letter = raw[0]
    if letter:
        return f"{letter.upper()}:\\"
    if anchor:
        return anchor
    return ""


# ---------------------------------------------------------------------------
# Adaptateurs graphiques présents (SetupAPI + registre, sans PowerShell ni WMI).
# ---------------------------------------------------------------------------


def _make_display_class_guid() -> _GUID:
    d1, d2, d3 = _DISPLAY_CLASS_GUID_DATA
    return _GUID(d1, d2, d3, (ctypes.c_ubyte * 8)(*_DISPLAY_CLASS_GUID_TAIL))


def _read_setupapi_string(setupapi: Any, handle: Any, devinfo: Any, prop: int) -> str | None:
    buf = (ctypes.c_ubyte * 2048)()
    reg_type = ctypes.c_uint32(0)
    req_size = ctypes.c_uint32(0)
    ok = setupapi.SetupDiGetDeviceRegistryPropertyW(
        handle,
        ctypes.byref(devinfo),
        prop,
        ctypes.byref(reg_type),
        buf,
        len(buf),
        ctypes.byref(req_size),
    )
    if not ok or reg_type.value not in (_REG_SZ, _REG_EXPAND_SZ):
        return None
    wchar_size = ctypes.sizeof(ctypes.c_wchar)
    max_bytes = int(req_size.value) if int(req_size.value) > 0 else len(buf)
    max_chars = min(max_bytes // wchar_size, len(buf) // wchar_size)
    if max_chars <= 0:
        return None
    try:
        text = ctypes.wstring_at(
            ctypes.addressof(buf), max_chars
        ).split("\x00", 1)[0].strip()
    except (ValueError, OSError):
        return None
    text = " ".join(text.split())
    return text or None


def _is_safe_driver_subkey(driver_rel: str) -> bool:
    if not driver_rel or len(driver_rel) > 200 or ".." in driver_rel:
        return False
    return all(ch not in driver_rel for ch in ("/", "\x00", ":"))


def _read_driver_key_info(driver_rel: str) -> tuple[str | None, int | None]:
    """``(DriverDesc, qwMemorySize)`` de la sous-clé pilote ; chaque champ est isolé."""
    if winreg is None or not _is_safe_driver_subkey(driver_rel):
        return None, None
    key_path = r"SYSTEM\CurrentControlSet\Control\Class" + "\\" + driver_rel.strip("\\")
    desc: str | None = None
    mem: int | None = None
    try:
        key_ctx = _open_registry_key(winreg.HKEY_LOCAL_MACHINE, key_path)
    except OSError:
        return None, None
    with key_ctx as key:
        try:
            val = winreg.QueryValueEx(key, "DriverDesc")[0]
            if isinstance(val, str) and val.strip():
                desc = " ".join(val.split())
        except OSError:
            desc = None
        try:
            raw_mem = winreg.QueryValueEx(key, "HardwareInformation.qwMemorySize")[0]
            if isinstance(raw_mem, int) and not isinstance(raw_mem, bool):
                if raw_mem > 0:
                    mem = int(raw_mem)
            elif isinstance(raw_mem, (bytes, bytearray)) and 4 <= len(raw_mem) <= 16:
                candidate = int.from_bytes(bytes(raw_mem[:8]), "little")
                if candidate > 0:
                    mem = candidate
        except OSError:
            mem = None
    return desc, mem


def _collect_present_display_adapters() -> tuple[GpuInfo, ...]:  # pragma: no cover - ctypes Windows
    from ctypes import wintypes

    setupapi = _setupapi()
    guid = _make_display_class_guid()

    setupapi.SetupDiGetClassDevsW.argtypes = [
        ctypes.POINTER(_GUID),
        wintypes.LPCWSTR,
        wintypes.HWND,
        wintypes.DWORD,
    ]
    setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    setupapi.SetupDiEnumDeviceInfo.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_SP_DEVINFO_DATA),
    ]
    setupapi.SetupDiEnumDeviceInfo.restype = wintypes.BOOL
    setupapi.SetupDiGetDeviceRegistryPropertyW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_SP_DEVINFO_DATA),
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPBYTE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    setupapi.SetupDiGetDeviceRegistryPropertyW.restype = wintypes.BOOL
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

    invalid_handle = ctypes.c_void_p(-1).value
    handle = setupapi.SetupDiGetClassDevsW(
        ctypes.byref(guid), None, None, _DIGCF_PRESENT
    )
    if handle is None or handle == invalid_handle:
        return ()

    gpus: list[GpuInfo] = []
    try:
        index = 0
        while True:
            devinfo = _SP_DEVINFO_DATA()
            devinfo.cbSize = ctypes.sizeof(_SP_DEVINFO_DATA)
            if not setupapi.SetupDiEnumDeviceInfo(handle, index, ctypes.byref(devinfo)):
                break
            index += 1

            driver_rel = _read_setupapi_string(setupapi, handle, devinfo, _SPDRP_DRIVER)
            drv_desc: str | None = None
            mem: int | None = None
            if driver_rel:
                drv_desc, mem = _read_driver_key_info(driver_rel)

            desc = _read_setupapi_string(setupapi, handle, devinfo, _SPDRP_DEVICEDESC)
            name: str | None = None
            for candidate in (desc, drv_desc):
                if candidate and not candidate.startswith("\\Device\\"):
                    name = candidate
                    break
            if not name:
                continue
            gpus.append(GpuInfo(name=name, memory_bytes=mem))
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(ctypes.c_void_p(handle))
    return tuple(gpus)


def collect_os_gpus() -> tuple[GpuInfo, ...]:
    """GPU présentes vues par Windows (SetupAPI), ``()`` hors Windows ou en cas d'échec."""
    if sys.platform != "win32" or winreg is None:
        return ()
    try:
        return _collect_present_display_adapters()
    except Exception as exc:  # noqa: BLE001 - énumération matérielle non bloquante
        LOGGER.warning("Énumération des adaptateurs graphiques impossible : %s", exc)
        return ()


# ---------------------------------------------------------------------------
# Collecte de base (système pur, quelques millisecondes).
# ---------------------------------------------------------------------------


def collect_base_info(disk_path: Path | None = None) -> MachineInfo:
    """Collecte CPU, RAM, OS, GPU Windows et espace disque sans lancer Metashape."""
    cpu_name, cpu_raw = _read_cpu_names()
    topology = _read_cpu_topology() if sys.platform == "win32" else None
    logical_from_os = os.cpu_count() or 1
    if topology is not None:
        physical_cores, topo_threads = topology
        logical_threads: int | None = max(topo_threads, logical_from_os)
    else:
        physical_cores = None
        logical_threads = logical_from_os
    ram_total, ram_avail = _read_memory_bytes()
    os_label = _os_label()

    target = disk_path if disk_path is not None else Path(tempfile.gettempdir())
    target_str = os.fspath(target)
    disk_free, disk_total = _disk_usage_or_none(target_str)
    disk_anchor = disk_anchor_for(disk_path) if disk_path is not None else disk_anchor_for(Path(target_str))

    temp_free, _ = _disk_usage_or_none(tempfile.gettempdir())

    gpus = collect_os_gpus()
    gpu_source = "os" if gpus else "none"
    return MachineInfo(
        cpu_name=cpu_name,
        cpu_name_raw=cpu_raw,
        physical_cores=physical_cores,
        logical_threads=logical_threads,
        ram_total_bytes=ram_total,
        ram_available_bytes=ram_avail,
        os_label=os_label,
        gpus=gpus,
        gpu_source=gpu_source,
        disk_free_bytes=disk_free,
        disk_total_bytes=disk_total,
        disk_anchor=disk_anchor,
        temp_free_bytes=temp_free,
    )


# ---------------------------------------------------------------------------
# Sonde GPU Metashape (headless, annulable, hors dataset).
# ---------------------------------------------------------------------------


def stop_probe_process(process: Any, *, wait: bool = True) -> None:
    """Arrête uniquement le processus ``Popen`` passé (jamais par nom d'image)."""
    try:
        if process.poll() is None:
            process.terminate()
    except OSError:
        pass
    if not wait:
        return
    try:
        process.wait(timeout=PROBE_KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=PROBE_KILL_GRACE_SECONDS)
        except (subprocess.TimeoutExpired, OSError):
            pass
    except OSError:
        pass


def _is_real_popen(process: object) -> bool:
    return metashape_launcher._is_unmocked_real_popen(process)


def _communicate_probe_mocked(
    process: Any,
    timeout_seconds: float,
    cancel_event: threading.Event | None,
) -> ProbeRunResult:
    deadline = time.monotonic() + timeout_seconds
    output = ""
    while True:
        if cancel_event is not None and cancel_event.is_set():
            stop_probe_process(process, wait=True)
            return ProbeRunResult(
                output="", cancelled=True, returncode=process.poll()
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            stop_probe_process(process, wait=True)
            return ProbeRunResult(
                output="", timed_out=True, returncode=process.poll()
            )
        try:
            raw, _ = process.communicate(timeout=min(PROBE_POLL_SECONDS, remaining))
            output = raw if isinstance(raw, str) else (raw or b"").decode("utf-8", errors="replace")
            return ProbeRunResult(output=output, returncode=process.poll())
        except subprocess.TimeoutExpired:
            if process.poll() is not None:
                try:
                    raw, _ = process.communicate(timeout=1.0)
                    output = raw if isinstance(raw, str) else (raw or b"").decode("utf-8", errors="replace")
                except (subprocess.TimeoutExpired, OSError, ValueError):
                    pass
                return ProbeRunResult(output=output, returncode=process.poll())


def _read_real_probe_process(
    process: subprocess.Popen[str],
    timeout_seconds: float,
    cancel_event: threading.Event | None,
) -> ProbeRunResult:
    head_chunks: list[str] = []
    marker_lines: list[str] = []
    tail_chunks: deque[str] = deque()
    chunks_lock = threading.Lock()
    head_size = 0
    tail_size = 0

    def _drain_stdout() -> None:
        nonlocal head_size, tail_size
        stdout = process.stdout
        if stdout is None:
            return
        try:
            for line in iter(stdout.readline, ""):
                with chunks_lock:
                    if PROBE_SUMMARY_PREFIX in line:
                        if len(marker_lines) < 16:
                            marker_lines.append(line[:65536])
                        continue
                    if head_size < _MAX_STREAM_PART_CHARS:
                        head_chunks.append(line)
                        head_size += len(line)
                    else:
                        tail_chunks.append(line)
                        tail_size += len(line)
                        while tail_size > _MAX_STREAM_PART_CHARS and tail_chunks:
                            tail_size -= len(tail_chunks.popleft())
        except (OSError, ValueError):
            pass
        finally:
            try:
                stdout.close()
            except OSError:
                pass

    reader = threading.Thread(target=_drain_stdout, name="machine-probe-reader", daemon=True)
    reader.start()

    deadline = time.monotonic() + timeout_seconds
    timed_out = False
    cancelled = False
    while process.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        pause = min(PROBE_POLL_SECONDS, remaining)
        if cancel_event is not None:
            cancel_event.wait(pause)
        else:
            time.sleep(pause)

    # Ne jamais appeler ``stdout.close()`` depuis ce thread : sur CPython/Windows,
    # ``close()`` attend le verrou interne du buffer détenu par ``readline()`` tant
    # qu'un processus enfant maintient le pipe ouvert. Le thread lecteur daemon
    # ferme lui-même ``stdout`` dans son ``finally`` à l'EOF réel du pipe.
    if cancelled or timed_out:
        stop_probe_process(process, wait=True)
        reader.join(timeout=1.0)
    else:
        # Processus principal terminé : laisse le lecteur vider les lignes déjà
        # disponibles (notre marqueur JSON a été écrit avec flush=True).
        reader.join(timeout=PROBE_KILL_GRACE_SECONDS)

    with chunks_lock:
        parts = list(head_chunks)
        parts.extend(
            part if part.endswith("\n") else part + "\n"
            for part in marker_lines
        )
        parts.extend(tail_chunks)
        output_text = "".join(parts)
    return ProbeRunResult(
        output=output_text,
        timed_out=timed_out,
        cancelled=cancelled,
        returncode=process.returncode,
    )


def _run_probe_headless(
    executable: Path,
    script_path: Path,
    timeout_seconds: float,
    *,
    cancel_event: threading.Event | None = None,
    on_process_started: Callable[[subprocess.Popen[str]], None] | None = None,
    spawn_lock: threading.Lock | None = None,
) -> ProbeRunResult:
    """Lance ``metashape.exe -r <script_path>`` avec timeout, annulation et drainage.

    Le dossier de travail du sous-processus est le dossier temporaire système
    (jamais le dossier dataset). ``CREATE_NO_WINDOW`` évite toute console sous Windows.
    """
    if isinstance(timeout_seconds, bool) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        timeout_seconds = DEFAULT_PROBE_TIMEOUT_SECONDS
    exe_arg = metashape_launcher._resolve_executable_arg(Path(executable))
    script_abs = Path(os.path.abspath(os.fspath(script_path)))
    command = [str(exe_arg), "-r", str(script_abs)]
    if sys.platform.startswith("linux"):
        command += ["-platform", "offscreen"]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    process_env = os.environ.copy()
    process_env["PYTHONIOENCODING"] = "utf-8"
    lock_ctx = spawn_lock if spawn_lock is not None else contextlib.nullcontext()
    with lock_ctx:
        if cancel_event is not None and cancel_event.is_set():
            return ProbeRunResult(cancelled=True)
        try:
            process = subprocess.Popen(
                command,
                cwd=tempfile.gettempdir(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
                env=process_env,
            )
        except OSError as exc:
            msg = str(exc) or type(exc).__name__
            return ProbeRunResult(error=msg)
        if on_process_started is not None:
            try:
                on_process_started(process)
            except Exception as exc:  # noqa: BLE001 - le callback ne doit pas fuiter
                LOGGER.debug("Callback de suivi du processus de sonde : %s", exc)
        if cancel_event is not None and cancel_event.is_set():
            stop_probe_process(process, wait=True)
            return ProbeRunResult(cancelled=True, returncode=process.poll())

    if not _is_real_popen(process):
        return _communicate_probe_mocked(process, timeout_seconds, cancel_event)
    return _read_real_probe_process(process, timeout_seconds, cancel_event)


def parse_metashape_gpu_output(output: str) -> MetashapeGpuSnapshot | None:
    """Extrait et valide le premier JSON préfixé ``PROBE_SUMMARY_PREFIX`` de ``output``."""
    if not isinstance(output, str) or not output:
        return None
    payload: dict[str, Any] | None = None
    for line in output.splitlines():
        idx = line.find(PROBE_SUMMARY_PREFIX)
        if idx < 0:
            continue
        raw_json = line[idx + len(PROBE_SUMMARY_PREFIX) :].strip()
        if not raw_json or len(raw_json) > 1_000_000:
            continue
        try:
            candidate = json.loads(raw_json)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(candidate, dict):
            payload = candidate
            break
    if payload is None:
        return None

    err_raw = payload.get("error")
    script_error = (
        err_raw.strip()[:200]
        if isinstance(err_raw, str) and err_raw.strip()
        else None
    )
    gpu_mask = _non_negative_or_none(payload.get("gpu_mask"))
    cpu_raw = payload.get("cpu_enable")
    cpu_enable = cpu_raw if isinstance(cpu_raw, bool) else None

    if script_error is not None:
        return MetashapeGpuSnapshot(
            gpu_mask=gpu_mask,
            cpu_enable=cpu_enable,
            error_note=(
                f"La lecture GPU de Metashape a signalé une erreur ({script_error}) : "
                "GPU listés par Windows à la place."
            ),
        )

    raw_gpus = payload.get("gpus")
    items = raw_gpus if isinstance(raw_gpus, list) else []
    gpus: list[GpuInfo] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        name_raw = item.get("name")
        name = (
            " ".join(name_raw.split())
            if isinstance(name_raw, str) and name_raw.strip()
            else f"GPU {i + 1}"
        )
        mem_val = item.get("mem_size")
        if mem_val is None:
            mem_val = item.get("memory_bytes")
        vendor_raw = item.get("vendor")
        vendor = vendor_raw.strip() if isinstance(vendor_raw, str) else ""
        enabled = bool(gpu_mask & (1 << i)) if gpu_mask is not None else None
        gpus.append(
            GpuInfo(
                name=name,
                memory_bytes=_positive_or_none(mem_val),
                compute_units=_positive_or_none(item.get("compute_units")),
                clock_mhz=_positive_or_none(item.get("clock")),
                vendor=vendor,
                enabled=enabled,
            )
        )

    return MetashapeGpuSnapshot(
        gpus=tuple(gpus),
        gpu_mask=gpu_mask,
        cpu_enable=cpu_enable,
    )


def collect_metashape_gpus(
    executable: Path | None,
    *,
    timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    cancel_event: threading.Event | None = None,
    on_process_started: Callable[[subprocess.Popen[str]], None] | None = None,
    spawn_lock: threading.Lock | None = None,
) -> MetashapeGpuSnapshot:
    """Lit ``enumGPUDevices()`` / ``gpu_mask`` / ``cpu_enable`` via ``metashape.exe -r``.

    Refuse de lancer un processus si l'édition Standard est détectée ou si une
    instance ``metashape.exe`` est déjà ouverte (ou si ce contrôle est impossible).
    Le script temporaire est créé hors dataset et toujours supprimé. ``spawn_lock``
    optionnel sérialise atomiquement la vérification d'annulation et ``Popen``.
    """
    if isinstance(timeout_seconds, bool) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        timeout_seconds = DEFAULT_PROBE_TIMEOUT_SECONDS
    if cancel_event is not None and cancel_event.is_set():
        return MetashapeGpuSnapshot(cancelled=True)
    if executable is None:
        return MetashapeGpuSnapshot(
            error_note="Metashape n'est pas détecté : GPU listés par Windows."
        )

    try:
        if metashape_launcher.is_standard_edition(executable):
            return MetashapeGpuSnapshot(
                error_note=(
                    "L'édition Standard de Metashape ne permet pas les scripts Python : "
                    "configuration GPU de Metashape non lue, GPU listés par Windows."
                )
            )
    except Exception as exc:  # noqa: BLE001 - édition inconnue : on tente quand même
        LOGGER.debug("Détection d'édition Metashape non concluante : %s", exc)

    try:
        running = metashape_launcher.is_metashape_running()
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Contrôle d'instance Metashape en échec : %s", exc)
        running = None
    if running is True:
        return MetashapeGpuSnapshot(
            error_note=(
                "Metashape est déjà ouvert : fermez-le puis cliquez sur « Actualiser » "
                "pour lire sa configuration GPU (GPU listés par Windows pour l'instant)."
            )
        )
    if running is None:
        return MetashapeGpuSnapshot(
            error_note=(
                "Impossible de vérifier si une instance Metashape est ouverte : "
                "sonde GPU non lancée par précaution (GPU listés par Windows)."
            )
        )

    if cancel_event is not None and cancel_event.is_set():
        return MetashapeGpuSnapshot(cancelled=True)

    script_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix="pdfa_hwinfo_", suffix=".py")
        script_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_METASHAPE_GPU_SCRIPT)
        run = _run_probe_headless(
            Path(executable),
            script_path,
            timeout_seconds,
            cancel_event=cancel_event,
            on_process_started=on_process_started,
            spawn_lock=spawn_lock,
        )
    except OSError as exc:
        LOGGER.warning("Préparation du script de sonde GPU impossible : %s", exc)
        return MetashapeGpuSnapshot(
            error_note=f"Impossible de préparer le script de sonde GPU : {exc}. GPU listés par Windows."
        )
    except Exception as exc:  # noqa: BLE001 - la sonde ne doit jamais casser l'appelant
        LOGGER.exception("Erreur inattendue pendant la sonde GPU Metashape")
        return MetashapeGpuSnapshot(
            error_note=f"La lecture GPU de Metashape a échoué ({exc}). GPU listés par Windows."
        )
    finally:
        if script_path is not None:
            try:
                os.unlink(script_path)
            except OSError:
                pass

    if run.cancelled or (cancel_event is not None and cancel_event.is_set()):
        return MetashapeGpuSnapshot(cancelled=True)

    parsed = parse_metashape_gpu_output(run.output)
    if parsed is not None:
        if run.returncode not in (0, None):
            LOGGER.debug("Sonde GPU Metashape : code retour %s mais résumé valide", run.returncode)
        return parsed

    if run.timed_out:
        note = (
            f"La lecture GPU de Metashape a dépassé {timeout_seconds:.0f} s "
            "(pilotes lents ou fenêtre de licence non validée ?) : GPU listés par Windows."
        )
    elif run.error:
        note = f"Impossible de lancer Metashape en mode script ({run.error}) : GPU listés par Windows."
    else:
        LOGGER.warning(
            "Sonde GPU Metashape sans résumé (code %s) : %s",
            run.returncode,
            run.output.strip()[:200],
        )
        note = "Réponse GPU de Metashape absente ou illisible : GPU listés par Windows."
    return MetashapeGpuSnapshot(error_note=note)


# ---------------------------------------------------------------------------
# Formatage texte pour l'interface (pur, texte brut).
# ---------------------------------------------------------------------------


def _format_cpu_segment(info: MachineInfo) -> str:
    name = info.cpu_name.strip() if isinstance(info.cpu_name, str) else ""
    cores = _positive_or_none(info.physical_cores)
    threads = _positive_or_none(info.logical_threads)
    count_label = ""
    if cores is not None and threads is not None and threads >= cores:
        if cores == 1 and threads == 1:
            count_label = f"1{NBSP}cœur"
        elif cores == threads:
            count_label = f"{cores}{NBSP}cœurs"
        else:
            count_label = f"{cores}{NBSP}cœurs / {threads}{NBSP}threads"
    elif threads is not None:
        count_label = f"{threads}{NBSP}thread" if threads == 1 else f"{threads}{NBSP}threads"
    if name and count_label:
        return f"{name} ({count_label})"
    return name or count_label


def _clean_gpu_line_name(raw: str) -> str:
    text = _TRADEMARK_PATTERN.sub(" ", raw)
    return " ".join(text.split()) or raw


def _gpu_groups(
    gpus: tuple[GpuInfo, ...], *, show_enabled: bool
) -> list[tuple[str, int]]:
    """``[(libellé du groupe, nombre de cartes), ...]`` dans l'ordre d'apparition."""
    order: list[tuple[str, int | None, bool | None]] = []
    counts: dict[tuple[str, int | None, bool | None], int] = {}
    names: dict[tuple[str, int | None, bool | None], str] = {}
    for gpu in gpus:
        state = gpu.enabled if show_enabled else None
        key = (gpu.name, gpu.memory_bytes, state)
        if key not in counts:
            order.append(key)
            counts[key] = 0
            names[key] = _clean_gpu_line_name(gpu.name)
        counts[key] += 1

    groups: list[tuple[str, int]] = []
    for key in order:
        name = names[key]
        mem, state = key[1], key[2]
        count = counts[key]
        base = f"{count}{NBSP}×{NBSP}{name}" if count > 1 else name
        details: list[str] = []
        if mem is not None and mem > 0:
            details.append(_format_capacity_compact(mem))
        if show_enabled and state is not None:
            details.append("active" if state else "non cochée")
        suffix = f" ({', '.join(details)})" if details else ""
        groups.append((base + suffix, count))
    return groups


def _prioritize_os_gpus(gpus: tuple[GpuInfo, ...]) -> tuple[GpuInfo, ...]:
    """Place les GPU physiques avant les adaptateurs virtuels (tri stable, sans suppression)."""
    return tuple(
        sorted(
            gpus,
            key=lambda gpu: any(
                marker in gpu.name.casefold() for marker in _VIRTUAL_GPU_MARKERS
            ),
        )
    )


def _os_short_name(info: MachineInfo) -> str:
    label = info.os_label or ""
    if "Windows" in label:
        return "Windows"
    first = label.split()[0] if label.split() else ""
    return first or "système"


def _temp_label(info: MachineInfo) -> str:
    return "%TEMP%" if "Windows" in (info.os_label or "") else "TEMP"


def _format_gpu_summary(info: MachineInfo) -> str:
    """Segment GPU compact : au plus 2 groupes affichés puis ``+ N GPU`` exact."""
    if info.gpu_source == "metashape":
        if not info.gpus:
            return "GPU : aucune reconnue par Metashape"
        groups = _gpu_groups(info.gpus, show_enabled=True)
        prefix = "GPU "
    elif info.gpu_source == "os" and info.gpus:
        groups = _gpu_groups(_prioritize_os_gpus(info.gpus), show_enabled=False)
        prefix = f"GPU (vus par {_os_short_name(info)}) : "
    else:
        return "GPU : non déterminé"

    shown_labels = [label for label, _ in groups[:_MAX_GPU_GROUPS_SHOWN]]
    if len(groups) > _MAX_GPU_GROUPS_SHOWN:
        remaining_cards = sum(
            count for _, count in groups[_MAX_GPU_GROUPS_SHOWN:]
        )
        shown_labels.append(f"+ {remaining_cards} GPU")
    return prefix + " + ".join(shown_labels)


def _format_disk_segment(info: MachineInfo) -> str:
    if info.disk_free_bytes is None:
        return ""
    formatted = _format_capacity_compact(info.disk_free_bytes, allow_zero=True)
    return f"Disque libre {formatted}" if formatted else ""


def format_machine_summary(info: MachineInfo) -> str:
    """Ligne compacte « Cette machine : … » (avec retour à la ligne géré par Qt)."""
    if not isinstance(info, MachineInfo):
        return "Cette machine : informations indisponibles"
    cpu_segment = _format_cpu_segment(info)
    ram_value = _format_capacity_compact(info.ram_total_bytes, nominal_ram=True)
    ram_segment = f"RAM {ram_value}" if ram_value else ""
    segments = [
        seg
        for seg in (
            cpu_segment,
            ram_segment,
            _format_gpu_summary(info),
            _format_disk_segment(info),
        )
        if seg
    ]
    body = " · ".join(segments) if segments else "informations indisponibles"
    return f"Cette machine : {body}"


def _format_gpu_detail_lines(info: MachineInfo) -> list[str]:
    lines: list[str] = []
    if info.gpu_source == "metashape":
        if not info.gpus:
            lines.append(
                "GPU détectées par Metashape : aucune. Metashape calculera sur le CPU. "
                "Vérifiez les pilotes graphiques (OpenCL/CUDA) et Préférences → GPU dans Metashape."
            )
        else:
            lines.append("GPU vues par Metashape (Préférences → GPU) :")
            for gpu in info.gpus:
                state = (
                    "activée (cochée)" if gpu.enabled is True
                    else "non cochée" if gpu.enabled is False
                    else "état inconnu"
                )
                detail_parts: list[str] = []
                if gpu.memory_bytes:
                    detail_parts.append(f"mémoire : {fr_volume(gpu.memory_bytes)}")
                if gpu.compute_units:
                    unit_label = "unité de calcul" if gpu.compute_units == 1 else "unités de calcul"
                    detail_parts.append(f"{gpu.compute_units}{NBSP}{unit_label}")
                if gpu.clock_mhz:
                    detail_parts.append(f"fréquence : {gpu.clock_mhz}{NBSP}MHz")
                head = f"  - [{state}] {gpu.name}"
                tail = (" — " if detail_parts else "") + " · ".join(detail_parts)
                lines.append(head + tail)
            if info.gpu_mask is not None:
                enabled_count = sum(1 for gpu in info.gpus if gpu.enabled is True)
                lines.append(
                    f"GPU cochées dans Metashape : {enabled_count} sur {len(info.gpus)} "
                    f"(gpu_mask = 0x{info.gpu_mask:X})"
                )
            if info.cpu_enable is not None:
                cpu_flag = "oui" if info.cpu_enable else "non"
                lines.append(f"CPU utilisé pendant les calculs GPU (cpu_enable) : {cpu_flag}")
    elif info.gpu_source == "os" and info.gpus:
        lines.append(
            f"Adaptateurs graphiques présents vus par {_os_short_name(info)} "
            "(sans état de calcul Metashape) :"
        )
        for gpu in _prioritize_os_gpus(info.gpus):
            mem_txt = (
                f"mémoire rapportée : {fr_volume(gpu.memory_bytes)}"
                if gpu.memory_bytes
                else "mémoire non précisée (ex. mémoire partagée)"
            )
            lines.append(f"  - {gpu.name} — {mem_txt}")
    else:
        lines.append("GPU : non déterminées.")

    if info.gpus:
        lines.append(
            "Note : sur un GPU intégré (iGPU), la mémoire indiquée peut être partagée "
            "avec la RAM système."
        )
    return lines


def format_machine_tooltip(info: MachineInfo) -> str:
    """Infobulle texte brut détaillée (sans HTML)."""
    if not isinstance(info, MachineInfo):
        return "Informations de la machine indisponibles."
    lines: list[str] = []

    cpu_display = info.cpu_name_raw or info.cpu_name or "non déterminé"
    lines.append(f"Processeur : {cpu_display}")
    if info.physical_cores is not None and info.logical_threads is not None:
        lines.append(
            f"Topologie : {info.physical_cores}{NBSP}cœurs physiques / "
            f"{info.logical_threads}{NBSP}threads logiques"
        )
    elif info.logical_threads is not None:
        lines.append(f"Threads logiques : {info.logical_threads} (cœurs physiques non déterminés)")

    ram_total = _format_exact_or_unknown(info.ram_total_bytes)
    ram_avail = _format_exact_or_unknown(info.ram_available_bytes)
    lines.append(f"Mémoire RAM : {ram_total} au total · {ram_avail} disponible actuellement")
    lines.append(f"Système : {info.os_label}")
    lines.append("")
    lines.extend(_format_gpu_detail_lines(info))
    lines.append("")

    if info.disk_free_bytes is not None and info.disk_total_bytes is not None:
        disk_line = (
            f"Espace libre disque ({info.disk_anchor or 'volume de travail'}) : "
            f"{fr_volume(info.disk_free_bytes)} libres sur {fr_volume(info.disk_total_bytes)}"
        )
    elif info.disk_free_bytes is not None:
        disk_line = f"Espace libre disque ({info.disk_anchor or 'volume de travail'}) : {fr_volume(info.disk_free_bytes)}"
    else:
        disk_line = f"Espace libre disque ({info.disk_anchor or 'volume de travail'}) : non déterminé"
    lines.append(disk_line)
    temp_txt = (
        fr_volume(info.temp_free_bytes)
        if info.temp_free_bytes is not None
        else "non déterminé"
    )
    windows_scratch = ", scratch Metashape" if "Windows" in (info.os_label or "") else ""
    lines.append(
        f"Espace libre sur le disque temporaire ({_temp_label(info)}{windows_scratch}) : {temp_txt}"
    )

    if info.notes:
        lines.append("")
        lines.append("Remarques :")
        lines.extend(f"  • {note}" for note in info.notes)

    lines.append("")
    if info.gpu_source == "metashape":
        lines.append(
            "Cliquez sur « Actualiser » pour relire ces valeurs (par exemple après un "
            "changement dans Préférences → GPU de Metashape)."
        )
    else:
        lines.append(
            "Pour lire la configuration GPU propre à Metashape, fermez toute instance "
            "Metashape et toute opération en cours, puis cliquez sur « Actualiser »."
        )
    return "\n".join(lines)
