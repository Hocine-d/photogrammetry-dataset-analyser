"""Tests unitaires de ``services/machine_info.py`` (aucune dépendance Qt)."""

from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import FrozenInstanceError
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import Any, cast

import pytest

from rules.messages import NBSP
from services import machine_info, metashape_launcher
from services.machine_info import (
    DEFAULT_PROBE_TIMEOUT_SECONDS,
    PROBE_SUMMARY_PREFIX,
    GpuInfo,
    MachineInfo,
    MetashapeGpuSnapshot,
    ProbeRunResult,
    clean_cpu_name,
    collect_base_info,
    collect_metashape_gpus,
    collect_os_gpus,
    disk_anchor_for,
    format_machine_summary,
    format_machine_tooltip,
    parse_metashape_gpu_output,
)


class _FakeDllFunc:
    """Fonction de DLL factice acceptant l'affectation de ``argtypes``/``restype``."""

    def __init__(self, impl: Any) -> None:
        self._impl = impl
        self.argtypes: Any = None
        self.restype: Any = None

    def __call__(self, *args: Any) -> Any:
        return self._impl(*args)


def _write_u32(ptr: Any, value: int) -> None:
    ctypes.cast(ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value = value


def _make_cpu_info(**kwargs: Any) -> MachineInfo:
    base: dict[str, Any] = {
        "cpu_name": "Intel Core i7-3630QM",
        "cpu_name_raw": "Intel(R) Core(TM) i7-3630QM CPU @ 2.40GHz",
        "physical_cores": 4,
        "logical_threads": 8,
        "ram_total_bytes": 16 * 1024**3,
        "ram_available_bytes": 8 * 1024**3,
        "os_label": "Windows 11 64 bits",
        "gpus": (),
        "gpu_source": "none",
        "disk_free_bytes": 100 * 1024**3,
        "disk_total_bytes": 500 * 1024**3,
        "disk_anchor": "C:\\",
        "temp_free_bytes": 90 * 1024**3,
    }
    base.update(kwargs)
    return MachineInfo(**base)


# ---------------------------------------------------------------------------
# Formatage et immuabilité.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Intel(R) Core(TM) i7-3630QM CPU @ 2.40GHz", "Intel Core i7-3630QM"),
        ("AMD Ryzen 9 7950X 16-Core Processor", "AMD Ryzen 9 7950X"),
        ("13th Gen Intel(R) Core(TM) i9-13900K", "13th Gen Intel Core i9-13900K"),
        ("Intel(R) Core(TM) Ultra 9 285K", "Intel Core Ultra 9 285K"),
        ("Intel(R) Xeon(R) Gold 6338N CPU @ 2.20GHz", "Intel Xeon Gold 6338N"),
        ("", ""),
        (None, ""),
    ],
)
def test_clean_cpu_name(raw: Any, expected: str) -> None:
    assert clean_cpu_name(raw) == expected


def test_models_are_frozen_and_immutable_collections() -> None:
    info = _make_cpu_info(gpus=[GpuInfo("A")], notes=["n1"])
    assert isinstance(info.gpus, tuple)
    assert isinstance(info.notes, tuple)
    with pytest.raises(FrozenInstanceError):
        cast(Any, info).cpu_name = "autre"
    snap = MetashapeGpuSnapshot(gpus=[GpuInfo("B")])
    assert isinstance(snap.gpus, tuple)


def test_summary_full_metashape_and_exact_tooltip() -> None:
    info = _make_cpu_info(
        gpus=(
            GpuInfo("NVIDIA GeForce RTX 4070", memory_bytes=8 * 1024**3, enabled=True),
        ),
        gpu_source="metashape",
        gpu_mask=0xFFFFFFFF,
        cpu_enable=False,
    )
    text = format_machine_summary(info)
    assert text == (
        "Cette machine : Intel Core i7-3630QM (4\u00a0cœurs / 8\u00a0threads) · "
        f"RAM 16{NBSP}Go · GPU NVIDIA GeForce RTX 4070 (8{NBSP}Go, active) · "
        f"Disque libre 100{NBSP}Go"
    )
    tip = format_machine_tooltip(info)
    assert "Intel(R) Core(TM) i7-3630QM CPU @ 2.40GHz" in tip
    assert "15,99" not in tip and "16,00\u00a0Go" in tip
    assert "GPU cochées dans Metashape : 1 sur 1 (gpu_mask = 0xFFFFFFFF)" in tip
    assert "CPU utilisé pendant les calculs GPU (cpu_enable) : non" in tip
    assert "partagée" in tip
    assert "%TEMP%" in tip
    assert "Préférences → GPU" in tip


def test_summary_cpu_topologies_and_ram_nominal_rounding() -> None:
    # Cœurs physiques inconnus : on n'affiche que les threads (jamais de division par 2).
    t_only = format_machine_summary(
        _make_cpu_info(physical_cores=None, logical_threads=12)
    )
    assert "12" + NBSP + "threads" in t_only
    assert "cœur" not in t_only

    # Pas de SMT : 8 cœurs / 8 threads → « 8 cœurs ».
    no_smt = format_machine_summary(
        _make_cpu_info(physical_cores=8, logical_threads=8)
    )
    assert f"8{NBSP}cœurs" in no_smt and f"8{NBSP}threads" not in no_smt

    # RAM physique après réservation matérielle : 15,86 Go → 16 Go (nominal).
    gib = 1024**3
    nominal = format_machine_summary(_make_cpu_info(ram_total_bytes=int(15.86 * gib)))
    assert f"RAM 16{NBSP}Go" in nominal
    # Réserve iGPU importante : 6,2 Go ne sont pas inventés en 8 Go.
    honest = format_machine_summary(_make_cpu_info(ram_total_bytes=int(6.2 * gib)))
    assert f"RAM 6,2{NBSP}Go" in honest
    # RAM inférieure à 1 Go (machines extrêmes / VM contraintes).
    tiny = format_machine_summary(_make_cpu_info(ram_total_bytes=512 * 1024**2))
    assert f"RAM 512{NBSP}Mo" in tiny
    # Piège fr_number(x, 0) évité : 10,4 Go reste « 10,4 Go » (et non « 1 Go »).
    decimal_val = format_machine_summary(
        _make_cpu_info(ram_total_bytes=int(10.4 * gib))
    )
    assert f"RAM 10,4{NBSP}Go" in decimal_val


def test_summary_gpu_sources_and_zero_mask_and_none_fields() -> None:
    # Aucune GPU reconnue par Metashape : information explicite de calcul CPU.
    empty_ms = _make_cpu_info(gpu_source="metashape", gpus=(), gpu_mask=0)
    assert "GPU : aucune reconnue par Metashape" in format_machine_summary(empty_ms)
    assert "calculera sur le CPU" in format_machine_tooltip(empty_ms)

    # gpu_mask == 0 : toutes non cochées, jamais « active ».
    off = _make_cpu_info(
        gpus=(
            GpuInfo("GPU A", memory_bytes=2 * 1024**3, enabled=False),
            GpuInfo("GPU B", memory_bytes=None, enabled=False),
        ),
        gpu_source="metashape",
        gpu_mask=0,
    )
    line = format_machine_summary(off)
    assert line.count("non cochée") == 2 and "active" not in line
    assert "GPU cochées dans Metashape : 0 sur 2 (gpu_mask = 0x0)" in format_machine_tooltip(off)

    # Repli Windows : aucun état active/inactive affiché, même si enabled=True par erreur.
    os_info = _make_cpu_info(
        gpus=(GpuInfo("Intel(R) HD Graphics 4000", enabled=True, memory_bytes=None),),
        gpu_source="os",
    )
    os_line = format_machine_summary(os_info)
    assert "GPU (vus par Windows) : Intel HD Graphics 4000" in os_line
    assert "active" not in os_line and "non cochée" not in os_line
    # Le nom brut reste dans l'infobulle.
    assert "Intel(R) HD Graphics 4000" in format_machine_tooltip(os_info)

    # Source inconnue et champs None : segments RAM/disque omis proprement.
    unknown = _make_cpu_info(
        cpu_name=None,
        physical_cores=None,
        logical_threads=None,
        ram_total_bytes=None,
        disk_free_bytes=None,
        gpu_source="none",
        gpus=(),
    )
    u_line = format_machine_summary(unknown)
    assert u_line == "Cette machine : GPU : non déterminé"
    assert "None" not in u_line and "0\u00a0Go" not in u_line
    assert "non déterminé" in format_machine_tooltip(unknown)


def test_summary_multi_gpu_grouping_and_exact_remaining_count() -> None:
    gib = 1024**3
    gpus = tuple(
        [GpuInfo("RTX 3090", memory_bytes=24 * gib, enabled=True) for _ in range(2)]
        + [GpuInfo("Radeon RX 7900", memory_bytes=20 * gib, enabled=True) for _ in range(3)]
        + [GpuInfo("Arc A770", memory_bytes=16 * gib, enabled=False) for _ in range(4)]
    )
    info = _make_cpu_info(gpus=gpus, gpu_source="metashape", gpu_mask=0b101)
    line = format_machine_summary(info)
    assert " · GPU " in line  # un seul segment GPU
    assert f"2{NBSP}×{NBSP}RTX 3090" in line
    assert f"3{NBSP}×{NBSP}Radeon RX 7900" in line
    assert "+ 4 GPU" in line
    assert "Arc A770" not in line
    tip = format_machine_tooltip(info)
    assert tip.count("Arc A770") == 4  # l'infobulle liste chaque carte individuellement


def test_tooltip_lists_each_gpu_individually() -> None:
    info = _make_cpu_info(
        gpus=(GpuInfo("Twin GPU", memory_bytes=8 * 1024**3, enabled=True),) * 2,
        gpu_source="metashape",
        gpu_mask=3,
    )
    tip = format_machine_tooltip(info)
    assert tip.count("Twin GPU") == 2


def test_with_metashape_snapshot_immutability_and_no_duplicate_notes() -> None:
    base = _make_cpu_info(gpus=(GpuInfo("OS GPU"),), gpu_source="os")
    snap = MetashapeGpuSnapshot(
        gpus=(GpuInfo("MS GPU", enabled=True),), gpu_mask=1, cpu_enable=True
    )
    merged = base.with_metashape_snapshot(snap)
    assert base.gpu_source == "os" and base.gpus[0].name == "OS GPU"
    assert merged.gpu_source == "metashape" and merged.gpus[0].name == "MS GPU"
    assert merged.cpu_enable is True

    err = MetashapeGpuSnapshot(error_note="Metashape ouvert")
    once = base.with_metashape_snapshot(err)
    twice = once.with_metashape_snapshot(err)
    assert twice.notes.count("Metashape ouvert") == 1
    assert once.gpu_source == "os"

    cancel = MetashapeGpuSnapshot(cancelled=True)
    assert not cancel.available
    assert base.with_metashape_snapshot(cancel) is base


# ---------------------------------------------------------------------------
# Parsing de la sortie Metashape.
# ---------------------------------------------------------------------------


def _marker_line(payload: dict[str, Any]) -> str:
    return PROBE_SUMMARY_PREFIX + json.dumps(payload)


def test_parse_output_with_noise_crlf_and_bad_lines() -> None:
    out = (
        "Agisoft Metashape Professional version: 2.2.1 build\n"
        "Found 2 GPUs in 1.26911 sec (CUDA: 0.15 sec, OpenCL: 0.02 sec, Vulkan: 1.09 sec)\n"
        + PROBE_SUMMARY_PREFIX
        + "{pas du json}\n"
        + PROBE_SUMMARY_PREFIX
        + "[1, 2]\n"
        + _marker_line(
            {
                "gpus": [
                    {
                        "name": "NVIDIA L4",
                        "mem_size": 23570219008,
                        "compute_units": 58,
                        "clock": 2040,
                        "vendor": "Nvidia Corporation",
                    },
                    {"name": "AMD Radeon", "mem_size": None},
                ],
                "gpu_mask": 1,
                "cpu_enable": False,
            }
        )
        + "\nAutre log final\n"
    )
    snap = parse_metashape_gpu_output(out)
    assert snap is not None and snap.available
    assert len(snap.gpus) == 2
    first = snap.gpus[0]
    assert first.name == "NVIDIA L4"
    assert first.memory_bytes == 23570219008
    assert first.compute_units == 58 and first.clock_mhz == 2040
    assert first.enabled is True
    assert snap.gpus[1].enabled is False
    assert snap.cpu_enable is False

    assert parse_metashape_gpu_output("") is None
    assert parse_metashape_gpu_output("Found 0 GPUs\n") is None


def test_parse_output_defensive_types_and_high_bit_mask() -> None:
    payload = {
        "gpus": [
            "pas un dict",
            {"name": "", "mem_size": True, "clock": "1150", "vendor": 123},
            {"name": "Real GPU", "mem_size": -10, "compute_units": 0},
            {"name": "Second GPU", "memory_bytes": 4294967296},
            {"name": "High GPU", "mem_size": 1.5},
        ],
        "gpu_mask": (1 << 3),  # seul l'index 3 de la liste brute est actif? non : index parse
        "cpu_enable": "true",
    }
    snap = parse_metashape_gpu_output(_marker_line(payload))
    assert snap is not None
    # Le 1er élément (non dict) est ignoré : les 4 dicts forment les indices 0..3.
    assert len(snap.gpus) == 4
    assert snap.gpus[0].name == "GPU 2"  # index d'origine 1 dans la liste brute
    assert snap.gpus[0].memory_bytes is None
    assert snap.gpus[0].clock_mhz == 1150
    assert snap.gpus[0].vendor == ""
    assert snap.gpus[1].memory_bytes is None and snap.gpus[1].compute_units is None
    assert snap.gpus[2].memory_bytes == 4294967296
    assert snap.gpus[3].memory_bytes is None
    # Le bit 3 de ``gpu_mask`` correspond à l'index 3 dans la liste Metashape brute
    # (l'élément non-dict à l'index 0 est ignoré dans l'affichage mais conserve son rang).
    assert snap.gpus[2].enabled is True
    assert snap.gpus[3].enabled is False
    assert snap.cpu_enable is None  # chaîne « true » refusée

    for bad_mask in (True, -1, "abc", -0.5):
        s = parse_metashape_gpu_output(_marker_line({"gpus": [{"name": "X"}], "gpu_mask": bad_mask}))
        assert s is not None and s.gpu_mask is None and s.gpus[0].enabled is None

    full32 = parse_metashape_gpu_output(
        _marker_line({"gpus": [{"name": "X"}], "gpu_mask": 4294967295})
    )
    assert full32 is not None and full32.gpus[0].enabled is True


def test_parse_output_script_error_and_non_list_gpus() -> None:
    err_snap = parse_metashape_gpu_output(
        _marker_line({"gpus": [], "error": "boom " * 100, "gpu_mask": 3})
    )
    assert err_snap is not None and not err_snap.available
    assert err_snap.error_note is not None and len(err_snap.error_note) < 320

    weird = parse_metashape_gpu_output(_marker_line({"gpus": "oops", "gpu_mask": None}))
    assert weird is not None and weird.available and weird.gpus == ()


# ---------------------------------------------------------------------------
# Collecte système et topologies CPU simulées.
# ---------------------------------------------------------------------------


def test_collect_base_info_does_not_touch_metashape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine_info, "_read_cpu_names", lambda: ("AMD Ryzen 5", "AMD Ryzen 5"))
    monkeypatch.setattr(machine_info, "_read_cpu_topology", lambda: (6, 12))
    monkeypatch.setattr(machine_info, "_read_memory_bytes", lambda: (32 * 1024**3, 16 * 1024**3))
    monkeypatch.setattr(machine_info, "collect_os_gpus", lambda: (GpuInfo("GPU OS"),))
    monkeypatch.setattr(machine_info.os, "cpu_count", lambda: 8)
    monkeypatch.setattr(
        metashape_launcher, "is_metashape_running", lambda: pytest.fail("Metashape consulté")
    )

    info = collect_base_info(disk_path=Path.cwd())
    assert info.physical_cores == 6 and info.logical_threads == 12
    assert info.gpu_source == "os" and info.gpus[0].name == "GPU OS"
    assert info.disk_free_bytes is not None

    # Plafond logique : os.cpu_count > topologie → on prend le max, threads >= cœurs.
    monkeypatch.setattr(machine_info, "_read_cpu_topology", lambda: (16, 16))
    monkeypatch.setattr(machine_info.os, "cpu_count", lambda: 128)
    info2 = collect_base_info()
    assert info2.logical_threads == 128

    monkeypatch.setattr(machine_info, "_read_cpu_topology", lambda: None)
    monkeypatch.setattr(machine_info.os, "cpu_count", lambda: None)
    info3 = collect_base_info()
    assert info3.physical_cores is None and info3.logical_threads == 1


def test_non_windows_simulation_never_loads_windows_dlls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine_info.sys, "platform", "linux")
    monkeypatch.setattr(
        machine_info, "_kernel32", lambda: pytest.fail("kernel32 chargé hors Windows")
    )
    monkeypatch.setattr(
        machine_info, "_setupapi", lambda: pytest.fail("setupapi chargé hors Windows")
    )
    monkeypatch.setattr(
        machine_info, "_collect_present_display_adapters", lambda: pytest.fail("setupapi appelé")
    )
    assert machine_info._read_cpu_topology() is None
    assert machine_info.collect_os_gpus() == ()
    info = collect_base_info(disk_path=Path.cwd())
    assert info.physical_cores is None
    assert info.logical_threads and info.logical_threads >= 1
    assert info.gpu_source == "none"
    assert info.os_label


def _core_record(masks: list[int]) -> bytes:
    fixed = 8 + machine_info._PROCESSOR_RELATIONSHIP.GroupMask.offset
    stride = ctypes.sizeof(machine_info._GROUP_AFFINITY)
    size = fixed + len(masks) * stride
    raw = bytearray(size)
    ctypes.c_int.from_buffer(raw, 0).value = 0
    ctypes.c_uint32.from_buffer(raw, 4).value = size
    gc_off = (
        machine_info._SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX.Processor.offset
        + machine_info._PROCESSOR_RELATIONSHIP.GroupCount.offset
    )
    ctypes.c_ushort.from_buffer(raw, gc_off).value = len(masks)
    for i, mask in enumerate(masks):
        ctypes.c_size_t.from_buffer(raw, fixed + i * stride).value = mask
    return bytes(raw)


def _fake_topology_kernel(payload: bytes) -> Any:
    def impl(rel: int, buf_ptr: Any, len_ptr: Any) -> int:
        assert rel == 0
        if buf_ptr is None:
            _write_u32(len_ptr, len(payload))
            return 0
        ctypes.memmove(ctypes.cast(buf_ptr, ctypes.c_void_p), payload, len(payload))
        _write_u32(len_ptr, len(payload))
        return 1

    return SimpleNamespace(GetLogicalProcessorInformationEx=_FakeDllFunc(impl))


@pytest.mark.parametrize(
    ("cores", "expected"),
    [
        ([[0b11]] * 4, (4, 8)),  # 4c / 8t classique
        ([[0b1]] * 8, (8, 8)),  # 8c / 8t sans SMT
        ([[0b11]] * 96, (96, 192)),  # > 64 threads (multi-groupes)
        ([[0b11]] * 8 + [[0b1]] * 16, (24, 32)),  # hybride Intel 8 P + 16 E
        ([], None),  # aucune entrée cœur
    ],
)
def test_read_cpu_topology_simulated(
    cores: list[list[int]], expected: tuple[int, int] | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(machine_info.sys, "platform", "win32")
    payload = b"".join(_core_record(m) for m in cores)
    monkeypatch.setattr(
        machine_info, "_kernel32", lambda: _fake_topology_kernel(payload)
    )
    assert machine_info._read_cpu_topology() == expected


def test_read_cpu_topology_rejects_corrupt_sizes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine_info.sys, "platform", "win32")
    # Taille d'enregistrement nulle → arrêt sans boucle infinie, aucun cœur → None.
    bad = bytearray(64)
    ctypes.c_int.from_buffer(bad, 0).value = 0
    ctypes.c_uint32.from_buffer(bad, 4).value = 0
    monkeypatch.setattr(
        machine_info, "_kernel32", lambda: _fake_topology_kernel(bytes(bad))
    )
    assert machine_info._read_cpu_topology() is None


def test_read_cpu_names_rejects_cpuid_and_reads_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine_info.sys, "platform", "win32")

    class _KeyCtx:
        def __enter__(self) -> object:
            return object()

        def __exit__(self, *_args: object) -> None:
            return None

    fake_reg = SimpleNamespace(
        HKEY_LOCAL_MACHINE=1,
        KEY_READ=0x20019,
        KEY_WOW64_64KEY=0x100,
        OpenKey=lambda *a, **kw: _KeyCtx(),
        QueryValueEx=lambda key, name: ("AMD Ryzen 9 7950X 16-Core Processor", 1),
    )
    monkeypatch.setattr(machine_info, "winreg", fake_reg)
    clean, raw = machine_info._read_cpu_names()
    assert clean == "AMD Ryzen 9 7950X"
    assert raw == "AMD Ryzen 9 7950X 16-Core Processor"

    # Registre en échec + platform.processor() de type CPUID → nom non inventé.
    def broken_open(*_a: Any, **_kw: Any) -> Any:
        raise OSError("accès refusé")

    fake_reg.OpenKey = broken_open
    monkeypatch.setattr(
        machine_info.platform, "processor", lambda: "Intel64 Family 6 Model 58 Stepping 9, GenuineIntel"
    )
    assert machine_info._read_cpu_names() == (None, "")


# ---------------------------------------------------------------------------
# SetupAPI simulé (adaptateurs présents, noms et VRAM 64 bits).
# ---------------------------------------------------------------------------


class _FakeSetupApi:
    def __init__(self, devices: list[dict[str, Any]], handle: int = 1234) -> None:
        self.devices = devices
        self.destroy_calls = 0

        self.SetupDiGetClassDevsW = _FakeDllFunc(lambda *_a: handle)

        def enum_info(_h: Any, index: int, dev_ptr: Any) -> int:
            if index >= len(devices):
                return 0
            dev = ctypes.cast(dev_ptr, ctypes.POINTER(machine_info._SP_DEVINFO_DATA)).contents
            dev.DevInst = 500 + index
            return 1

        def get_prop(_h: Any, dev_ptr: Any, prop: int, type_ptr: Any, buf: Any, _n: int, _req: Any) -> int:
            inst = ctypes.cast(dev_ptr, ctypes.POINTER(machine_info._SP_DEVINFO_DATA)).contents.DevInst
            data = devices[inst - 500]
            value = data.get("props", {}).get(prop)
            if value is None:
                return 0
            _write_u32(type_ptr, 1)
            _write_u32(_req, ctypes.sizeof(ctypes.c_wchar) * (len(value) + 1))
            wbuf = ctypes.c_wchar_p(value)
            ctypes.memmove(buf, wbuf, ctypes.sizeof(ctypes.c_wchar) * (len(value) + 1))
            return 1

        def destroy(_h: Any) -> int:
            self.destroy_calls += 1
            return 1

        self.SetupDiEnumDeviceInfo = _FakeDllFunc(enum_info)
        self.SetupDiGetDeviceRegistryPropertyW = _FakeDllFunc(get_prop)
        self.SetupDiDestroyDeviceInfoList = _FakeDllFunc(destroy)


def test_setupapi_present_adapters_names_and_64bit_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine_info.sys, "platform", "win32")
    monkeypatch.setattr(machine_info, "winreg", SimpleNamespace(KEY_READ=0x20019))
    devices = [
        {"props": {0: "NVIDIA GeForce RTX 4090", 9: r"{cls}\0000"}, "mem": 24 * 1024**3},
        {"props": {0: "", 9: r"{cls}\0001"}, "desc": "Intel(R) Iris Xe Graphics", "mem": None},
        {"props": {0: r"\Device\NTPNP_PCI0099", 9: r"{cls}\0002"}, "desc": "AMD Radeon", "mem": 16 * 1024**3},
        {"props": {0: "", 9: None}, "desc": None, "mem": None},  # sans nom : ignoré
    ]
    fake_setup = _FakeSetupApi(devices)
    monkeypatch.setattr(machine_info, "_setupapi", lambda: fake_setup)

    by_subkey = {
        dev["props"][9]: dev for dev in devices if dev["props"].get(9)
    }

    class _RegCtx:
        def __init__(self, subkey: str) -> None:
            self.subkey = subkey

        def __enter__(self) -> str:
            return self.subkey

        def __exit__(self, *_a: object) -> None:
            return None

    def open_ctx(_root: Any, subkey: str, *_args: Any) -> _RegCtx:
        for drv in by_subkey:
            if subkey.endswith(drv):
                return _RegCtx(drv)
        raise OSError("clé absente")

    def query_on_current(key: str, value_name: str) -> tuple[Any, int]:
        matched = by_subkey.get(key)
        if matched is None:
            raise OSError("clé absente")
        if value_name == "DriverDesc":
            if matched.get("desc"):
                return matched["desc"], 1
            raise OSError("pas de DriverDesc")
        if value_name == "HardwareInformation.qwMemorySize":
            if matched["mem"] is not None:
                return matched["mem"], 11
            raise OSError("valeur absente")
        raise OSError("inconnu")

    fake_reg = SimpleNamespace(
        KEY_READ=0x20019,
        KEY_WOW64_64KEY=0x100,
        HKEY_LOCAL_MACHINE=1,
        OpenKey=open_ctx,
        QueryValueEx=query_on_current,
    )
    monkeypatch.setattr(machine_info, "winreg", fake_reg)

    gpus = collect_os_gpus()
    assert len(gpus) == 3
    assert gpus[0].name == "NVIDIA GeForce RTX 4090" and gpus[0].memory_bytes == 24 * 1024**3
    assert gpus[1].name == "Intel(R) Iris Xe Graphics" and gpus[1].memory_bytes is None
    # ``\Device\NTPNP...`` rejeté au profit de ``DriverDesc`` du registre.
    assert gpus[2].name == "AMD Radeon" and gpus[2].memory_bytes == 16 * 1024**3
    assert fake_setup.destroy_calls == 1


def test_setupapi_invalid_handle_and_exception_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine_info.sys, "platform", "win32")
    monkeypatch.setattr(machine_info, "winreg", SimpleNamespace(KEY_READ=1, KEY_WOW64_64KEY=0x100))
    invalid = ctypes.c_void_p(-1).value
    fake_bad = _FakeSetupApi([], handle=invalid)
    monkeypatch.setattr(machine_info, "_setupapi", lambda: fake_bad)
    assert collect_os_gpus() == ()
    assert fake_bad.destroy_calls == 0

    # Exception en pleine énumération : destroy appelé et liste vide retournée.
    fake_ok = _FakeSetupApi([{"props": {0: "GPU"}}])
    def broken_enum(*_a: Any) -> Any:
        raise RuntimeError("panne setupapi")

    fake_ok.SetupDiEnumDeviceInfo = _FakeDllFunc(broken_enum)
    monkeypatch.setattr(machine_info, "_setupapi", lambda: fake_ok)
    assert collect_os_gpus() == ()
    assert fake_ok.destroy_calls == 1


@pytest.mark.parametrize(
    ("driver_rel", "ok"),
    [
        (r"{cls}\0000", True),
        (r"{cls}\0001", True),
        (r"..\evil", False),
        ("a/b", False),
        ("a\x00b", False),
        ("", False),
    ],
)
def test_is_safe_driver_subkey(driver_rel: str, ok: bool) -> None:
    assert machine_info._is_safe_driver_subkey(driver_rel) is ok


# ---------------------------------------------------------------------------
# Sonde Metashape : préconditions, exécution, nettoyage, timeout et annulation.
# ---------------------------------------------------------------------------


def test_metashape_probe_refuses_without_launching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[Any] = []
    monkeypatch.setattr(
        machine_info, "_run_probe_headless", lambda *a, **kw: called.append((a, kw))
    )
    monkeypatch.setattr(metashape_launcher, "is_standard_edition", lambda _e: True)
    snap = collect_metashape_gpus(Path("metashape.exe"))
    assert not snap.available and "Standard" in (snap.error_note or "")
    assert called == []

    monkeypatch.setattr(metashape_launcher, "is_standard_edition", lambda _e: False)
    monkeypatch.setattr(metashape_launcher, "is_metashape_running", lambda: True)
    snap_running = collect_metashape_gpus(Path("metashape.exe"))
    assert not snap_running.available and "déjà ouvert" in (snap_running.error_note or "")

    monkeypatch.setattr(metashape_launcher, "is_metashape_running", lambda: None)
    snap_unknown = collect_metashape_gpus(Path("metashape.exe"))
    assert not snap_unknown.available and "Impossible de vérifier" in (snap_unknown.error_note or "")

    monkeypatch.setattr(metashape_launcher, "is_metashape_running", lambda: False)
    ev = threading.Event()
    ev.set()
    snap_cancel = collect_metashape_gpus(Path("metashape.exe"), cancel_event=ev)
    assert snap_cancel.cancelled
    assert called == []

    none_exe = collect_metashape_gpus(None)
    assert not none_exe.available


def test_collect_metashape_gpus_temp_script_outside_dataset_and_cleaned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(metashape_launcher, "is_standard_edition", lambda _e: False)
    monkeypatch.setattr(metashape_launcher, "is_metashape_running", lambda: False)
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    seen_scripts: list[Path] = []

    def fake_run(exe: Path, script: Path, timeout: float, **_kw: Any) -> ProbeRunResult:
        seen_scripts.append(script)
        assert script.is_file()
        content = script.read_text(encoding="utf-8")
        assert "enumGPUDevices" in content and "gpu_mask" in content
        assert not str(script).startswith(str(dataset))
        payload = {"gpus": [{"name": "MS GPU", "mem_size": 8 * 1024**3}], "gpu_mask": 1}
        return ProbeRunResult(output="log\n" + _marker_line(payload) + "\n", returncode=0)

    monkeypatch.setattr(machine_info, "_run_probe_headless", fake_run)
    snap = collect_metashape_gpus(tmp_path / "metashape.exe")
    assert snap.available and snap.gpus[0].name == "MS GPU"
    assert len(seen_scripts) == 1 and not seen_scripts[0].exists()


def test_collect_metashape_gpus_timeout_and_crash_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(metashape_launcher, "is_standard_edition", lambda _e: False)
    monkeypatch.setattr(metashape_launcher, "is_metashape_running", lambda: False)
    scripts: list[Path] = []

    def fake_timeout(_e: Path, script: Path, _t: float, **_kw: Any) -> ProbeRunResult:
        scripts.append(script)
        return ProbeRunResult(timed_out=True, returncode=-15)

    monkeypatch.setattr(machine_info, "_run_probe_headless", fake_timeout)
    snap = collect_metashape_gpus(Path("metashape.exe"), timeout_seconds=12.0)
    assert not snap.available and "12 s" in (snap.error_note or "")
    assert scripts and not scripts[0].exists()

    def fake_boom(_e: Path, script: Path, _t: float, **_kw: Any) -> ProbeRunResult:
        scripts.append(script)
        raise RuntimeError("inattendu")

    monkeypatch.setattr(machine_info, "_run_probe_headless", fake_boom)
    snap2 = collect_metashape_gpus(Path("metashape.exe"))
    assert not snap2.available and "inattendu" in (snap2.error_note or "")
    assert not scripts[-1].exists()


def test_valid_marker_accepted_even_with_nonzero_returncode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metashape_launcher, "is_standard_edition", lambda _e: False)
    monkeypatch.setattr(metashape_launcher, "is_metashape_running", lambda: False)
    payload = {"gpus": [{"name": "GPU fini avant crash teardown"}], "gpu_mask": 1}

    monkeypatch.setattr(
        machine_info,
        "_run_probe_headless",
        lambda *_a, **_kw: ProbeRunResult(output=_marker_line(payload), returncode=3221225477),
    )
    snap = collect_metashape_gpus(Path("metashape.exe"))
    assert snap.available and snap.gpus[0].name == "GPU fini avant crash teardown"


def test_run_probe_headless_command_contract_and_fake_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.services.metashape_helpers import FakeProcess

    captured: dict[str, Any] = {}
    proc = FakeProcess(output=_marker_line({"gpus": []}), returncode=0)
    proc.poll_value = 0

    def fake_popen(command: list[str], **kwargs: Any) -> FakeProcess:
        captured.update(command=command, kwargs=kwargs)
        return proc

    monkeypatch.setattr(machine_info.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(machine_info.sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)

    res = machine_info._run_probe_headless(Path("metashape.exe"), tmp_path / "s.py", 5.0)
    assert not res.cancelled and not res.timed_out
    assert captured["command"] == ["metashape.exe", "-r", str(tmp_path / "s.py")]
    assert captured["kwargs"]["cwd"] == tempfile.gettempdir()
    assert captured["kwargs"]["creationflags"] == 0x08000000
    assert not captured["kwargs"].get("shell", False)
    assert captured["kwargs"]["env"]["PYTHONIOENCODING"] == "utf-8"

    # Hors Windows : ajoute -platform offscreen et pas de CREATE_NO_WINDOW.
    monkeypatch.setattr(machine_info.sys, "platform", "linux")
    machine_info._run_probe_headless(Path("metashape"), tmp_path / "s.py", 5.0)
    assert captured["command"][-2:] == ["-platform", "offscreen"]
    assert captured["kwargs"]["creationflags"] == 0

    # Timeout persistant sur processus factice → terminate/wait appelés.
    class _AlwaysTimeout:
        def __init__(self) -> None:
            self.terminated = 0
            self.killed = 0
            self.returncode: int | None = None
            self.stdout = SimpleNamespace(close=lambda: None)

        def communicate(self, timeout: float | None = None) -> Any:
            raise subprocess.TimeoutExpired(cmd="metashape.exe", timeout=timeout)

        def poll(self) -> int | None:
            return self.returncode

        def terminate(self) -> None:
            self.terminated += 1
            self.returncode = -15

        def kill(self) -> None:
            self.killed += 1
            self.returncode = -9

        def wait(self, timeout: float | None = None) -> int:
            self.returncode = -15
            return -15

    always = _AlwaysTimeout()
    monkeypatch.setattr(machine_info.subprocess, "Popen", lambda *a, **k: always)
    monkeypatch.setattr(machine_info.sys, "platform", "win32")
    res_to = machine_info._run_probe_headless(Path("metashape.exe"), tmp_path / "s.py", 0.2)
    assert res_to.timed_out and not res_to.cancelled and always.terminated == 1


def test_run_probe_headless_real_python_subprocess_timeout_and_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exerce le vrai ``Popen`` (thread lecteur de pipe) avec ``python -c`` au lieu de Metashape."""
    real_popen_cls = subprocess.Popen

    def wrapping_popen(command: list[str], **kwargs: Any) -> Any:
        # Remplace « metashape.exe -r script » par un vrai script Python équivalent.
        script_path = Path(command[2])
        return real_popen_cls([sys.executable, str(script_path)], **kwargs)

    monkeypatch.setattr(machine_info.subprocess, "Popen", wrapping_popen)

    script_ok = tmp_path / "ok.py"
    script_ok.write_text(
        "import sys\n"
        "print('Found 0 GPUs in 0.01 sec', flush=True)\n"
        f"print('{PROBE_SUMMARY_PREFIX}' + '{{\"gpus\": [], \"gpu_mask\": 0}}', flush=True)\n",
        encoding="utf-8",
    )
    res_ok = machine_info._run_probe_headless(Path("dummy-metashape"), script_ok, 15.0)
    assert res_ok.returncode == 0 and not res_ok.timed_out and not res_ok.cancelled
    snap = parse_metashape_gpu_output(res_ok.output)
    assert snap is not None and snap.available and snap.gpus == ()

    # Timeout réel : processus endormi tué et rejoint.
    script_sleep = tmp_path / "sleep.py"
    script_sleep.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    t0 = time.monotonic()
    res_to = machine_info._run_probe_headless(Path("dummy"), script_sleep, 0.5)
    dt = time.monotonic() - t0
    assert res_to.timed_out and not res_to.cancelled and dt < 15.0

    # Annulation externe réelle via ``cancel_event``.
    ev = threading.Event()
    timer = threading.Timer(0.4, ev.set)
    timer.start()
    try:
        t0 = time.monotonic()
        res_c = machine_info._run_probe_headless(
            Path("dummy"), script_sleep, 20.0, cancel_event=ev
        )
        dt_c = time.monotonic() - t0
    finally:
        timer.cancel()
    assert res_c.cancelled and not res_c.timed_out and dt_c < 10.0


def test_default_timeout_constant_is_sane() -> None:
    assert DEFAULT_PROBE_TIMEOUT_SECONDS >= 30.0


def test_disk_anchor_for() -> None:
    assert disk_anchor_for(None) == ""
    anchor = disk_anchor_for(Path.cwd())
    assert anchor and (anchor.endswith("\\") or anchor.endswith("/"))


# ---------------------------------------------------------------------------
# Chemins réels du thread lecteur de pipe (sans patcher subprocess.Popen global)
# et branches de repli complémentaires.
# ---------------------------------------------------------------------------


def _spawn_real_python(code: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def test_real_reader_thread_reads_full_output() -> None:
    proc = _spawn_real_python(
        "print('Found 1 GPU in 0.2 sec', flush=True)\n"
        f"print('{PROBE_SUMMARY_PREFIX}' + '{{\"gpus\": [{{\"name\": \"Reader GPU\"}}], \"gpu_mask\": 1}}', flush=True)\n"
    )
    res = machine_info._read_real_probe_process(proc, 15.0, None)
    assert res.returncode == 0 and not res.timed_out and not res.cancelled
    assert "Found 1 GPU" in res.output
    snap = parse_metashape_gpu_output(res.output)
    assert snap is not None and snap.available and snap.gpus[0].name == "Reader GPU"


def test_real_reader_thread_timeout_and_cancel_terminate_process() -> None:
    code = "import time\ntime.sleep(30)\n"
    proc_to = _spawn_real_python(code)
    t0 = time.monotonic()
    res_to = machine_info._read_real_probe_process(proc_to, 0.4, None)
    assert res_to.timed_out and not res_to.cancelled
    assert proc_to.poll() is not None
    assert time.monotonic() - t0 < 12.0

    proc_c = _spawn_real_python(code)
    ev = threading.Event()
    timer = threading.Timer(0.3, ev.set)
    timer.start()
    try:
        res_c = machine_info._read_real_probe_process(proc_c, 20.0, ev)
    finally:
        timer.cancel()
    assert res_c.cancelled and not res_c.timed_out
    assert proc_c.poll() is not None


def test_real_reader_thread_pipe_held_by_grandchild_does_not_hang(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Le parent imprime le marqueur et quitte, mais un enfant garde stdout ouvert."""
    monkeypatch.setattr(machine_info, "PROBE_KILL_GRACE_SECONDS", 0.3)
    code = (
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)'], "
        "stdout=sys.stdout, stderr=sys.stdout)\n"
        f"print('{PROBE_SUMMARY_PREFIX}' + '{{\"gpus\": []}}', flush=True)\n"
    )
    proc = _spawn_real_python(code)
    t0 = time.monotonic()
    res = machine_info._read_real_probe_process(proc, 15.0, None)
    dt = time.monotonic() - t0
    # Retour bien avant la fin des 6 s du petit-enfant (fermeture de notre handle stdout).
    assert dt < 5.5
    assert proc.poll() is not None
    assert PROBE_SUMMARY_PREFIX in res.output


def test_communicate_mocked_retries_and_process_exit_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _ExitDuringTimeout:
        def __init__(self) -> None:
            self.calls = 0
            self._code: int | None = None
            self.stdout = SimpleNamespace(close=lambda: None)

        def communicate(self, timeout: float | None = None) -> Any:
            self.calls += 1
            if self.calls == 1:
                self._code = 0
                raise subprocess.TimeoutExpired(cmd="x", timeout=timeout)
            return "ligne finale", None

        def poll(self) -> int | None:
            return self._code

        def terminate(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

    fake = _ExitDuringTimeout()
    monkeypatch.setattr(machine_info.subprocess, "Popen", lambda *a, **k: fake)
    out = machine_info._run_probe_headless(Path("metashape.exe"), Path("s.py"), 2.0)
    assert out.output == "ligne finale" and out.returncode == 0 and fake.calls == 2


def test_stop_probe_process_escalates_to_kill_on_stubborn_process() -> None:
    class _Stubborn:
        def __init__(self) -> None:
            self.killed = 0
            self.wait_calls = 0

        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            self.killed += 1

        def wait(self, timeout: float | None = None) -> int:
            self.wait_calls += 1
            if self.wait_calls == 1:
                raise subprocess.TimeoutExpired(cmd="x", timeout=timeout)
            return -9

    stubborn = _Stubborn()
    machine_info.stop_probe_process(stubborn, wait=True)
    assert stubborn.killed == 1 and stubborn.wait_calls == 2


def test_run_probe_headless_oserror_on_popen(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_popen(*_a: Any, **_kw: Any) -> Any:
        raise OSError("exécutable introuvable")

    monkeypatch.setattr(machine_info.subprocess, "Popen", broken_popen)
    res = machine_info._run_probe_headless(Path("absent.exe"), Path("s.py"), 5.0)
    assert res.error and "introuvable" in res.error and res.returncode is None


def test_run_probe_headless_invalid_timeout_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.services.metashape_helpers import FakeProcess

    seen: list[float] = []

    class _P(FakeProcess):
        def communicate(self, timeout: float | None = None) -> Any:
            seen.append(float(timeout or 0))
            self.poll_value = 0
            return self.output, None

    monkeypatch.setattr(
        machine_info.subprocess, "Popen", lambda *a, **k: _P(output="ok", returncode=0)
    )
    res = machine_info._run_probe_headless(
        Path("metashape.exe"), Path("s.py"), float("nan")
    )
    assert res.output == "ok" and seen


def test_collect_metashape_gpus_remaining_fallback_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        metashape_launcher,
        "is_standard_edition",
        lambda _e: (_ for _ in ()).throw(RuntimeError("edition illisible")),
    )
    monkeypatch.setattr(
        metashape_launcher,
        "is_metashape_running",
        lambda: (_ for _ in ()).throw(RuntimeError("tasklist HS")),
    )
    snap = collect_metashape_gpus(Path("metashape.exe"))
    assert not snap.available and "Impossible de vérifier" in (snap.error_note or "")

    monkeypatch.setattr(metashape_launcher, "is_standard_edition", lambda _e: False)
    monkeypatch.setattr(metashape_launcher, "is_metashape_running", lambda: False)
    ev = threading.Event()

    def run_and_cancel(*_a: Any, **_kw: Any) -> ProbeRunResult:
        ev.set()
        return ProbeRunResult(output=_marker_line({"gpus": []}))

    monkeypatch.setattr(machine_info, "_run_probe_headless", run_and_cancel)
    s_c = collect_metashape_gpus(Path("metashape.exe"), cancel_event=ev)
    assert s_c.cancelled

    monkeypatch.setattr(
        machine_info,
        "_run_probe_headless",
        lambda *_a, **_kw: ProbeRunResult(error="access denied"),
    )
    s_err = collect_metashape_gpus(Path("metashape.exe"))
    assert not s_err.available and "access denied" in (s_err.error_note or "")

    monkeypatch.setattr(
        machine_info,
        "_run_probe_headless",
        lambda *_a, **_kw: ProbeRunResult(output="sortie quelconque", returncode=1),
    )
    s_junk = collect_metashape_gpus(Path("metashape.exe"))
    assert not s_junk.available and "illisible" in (s_junk.error_note or "")


def test_collect_metashape_gpus_mkstemp_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metashape_launcher, "is_standard_edition", lambda _e: False)
    monkeypatch.setattr(metashape_launcher, "is_metashape_running", lambda: False)
    monkeypatch.setattr(
        machine_info.tempfile,
        "mkstemp",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("disque plein")),
    )
    s_mk = collect_metashape_gpus(Path("metashape.exe"))
    assert not s_mk.available and "disque plein" in (s_mk.error_note or "")


# ---------------------------------------------------------------------------
# Correctifs de robustesse multi-machines.
# ---------------------------------------------------------------------------


def test_format_disk_zero_free_and_capacity_unit_boundaries() -> None:
    zero_disk = _make_cpu_info(
        disk_free_bytes=0, disk_total_bytes=500 * 1024**3
    )
    line = format_machine_summary(zero_disk)
    assert f"Disque libre 0{NBSP}Go" in line
    tip = format_machine_tooltip(zero_disk)
    assert "0" in tip and "octet" in tip

    for ram_total in (None, 0):
        no_ram = format_machine_summary(_make_cpu_info(ram_total_bytes=ram_total))
        assert "RAM" not in no_ram

    assert (
        machine_info._format_capacity_compact(int(1023.9 * 1024**2))
        == f"1{NBSP}Go"
    )
    assert (
        machine_info._format_capacity_compact(
            int(1023.5 * 1024**3), nominal_ram=True
        )
        == f"1{NBSP}To"
    )
    assert (
        machine_info._format_capacity_compact(
            int(1023.96 * 1024**3), nominal_ram=False
        )
        == f"1{NBSP}To"
    )
    assert (
        machine_info._format_capacity_compact(
            int(15.86 * 1024**3), nominal_ram=True
        )
        == f"16{NBSP}Go"
    )
    assert machine_info._format_capacity_compact(0) == ""
    assert machine_info._format_capacity_compact(0, allow_zero=True) == f"0{NBSP}Go"


def test_disk_anchor_for_normalization_and_relative() -> None:
    assert disk_anchor_for(None) == ""
    assert disk_anchor_for(Path("rel/photos")) == ""
    assert disk_anchor_for(PureWindowsPath("c:/photos")) == "C:\\"
    assert (
        disk_anchor_for(PureWindowsPath(r"\\server\share\dir"))
        == "\\\\server\\share\\"
    )
    cwd_anchor = disk_anchor_for(Path.cwd())
    assert cwd_anchor and (cwd_anchor.endswith("\\") or cwd_anchor.endswith("/"))


def test_clean_cpu_name_nul_trademark_digit_and_virtual() -> None:
    assert clean_cpu_name("Intel(R) Core(TM) i7-8700\x00\x00") == "Intel Core i7-8700"
    assert (
        clean_cpu_name("Intel(R) Core(TM)2 Duo CPU T7250 @ 2.00GHz")
        == "Intel Core2 Duo CPU T7250"
    )
    assert clean_cpu_name("Virtual CPU @ 2.00GHz") == "Virtual CPU"
    assert machine_info._is_usable_cpu_label("x86_64") is False
    assert machine_info._is_usable_cpu_label("arm64") is False
    assert machine_info._is_usable_cpu_label("Intel Core i7") is True


def test_read_cpu_topology_multi_group_single_core_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(machine_info.sys, "platform", "win32")
    single = _core_record([0b11, 0b1111])
    monkeypatch.setattr(
        machine_info, "_kernel32", lambda: _fake_topology_kernel(single)
    )
    assert machine_info._read_cpu_topology() == (1, 6)

    two = _core_record([0b11, 0b1]) + _core_record([0b10, 0b10])
    monkeypatch.setattr(
        machine_info, "_kernel32", lambda: _fake_topology_kernel(two)
    )
    assert machine_info._read_cpu_topology() == (2, 5)


def test_os_label_windows_server_and_arm64(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine_info.sys, "platform", "win32")
    monkeypatch.setattr(machine_info.platform, "machine", lambda: "AMD64")
    monkeypatch.delenv("PROCESSOR_ARCHITEW6432", raising=False)
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "AMD64")

    def label_for(build: int, product_type: int) -> str:
        monkeypatch.setattr(
            machine_info.sys,
            "getwindowsversion",
            lambda: SimpleNamespace(
                build=build, major=10, product_type=product_type
            ),
            raising=False,
        )
        return machine_info._os_label()

    server_2022 = label_for(20348, product_type=3)
    assert server_2022.startswith("Windows Server 2022")
    assert "Windows 10" not in server_2022
    assert label_for(26100, product_type=3).startswith("Windows Server 2025")
    assert label_for(17763, product_type=3).startswith("Windows Server 2019")
    assert label_for(20348, product_type=1).startswith("Windows 10")

    monkeypatch.setattr(machine_info.platform, "machine", lambda: "AMD64")
    monkeypatch.setenv("PROCESSOR_ARCHITEW6432", "ARM64")
    arm_label = label_for(22000, product_type=1)
    assert "ARM64 64 bits" in arm_label


def test_driver_qwmemsize_reg_binary_and_dword(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _KeyCtx:
        def __init__(self, values: dict[str, object]) -> None:
            self.values = values

        def __enter__(self) -> _KeyCtx:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def make_reg(
        values: dict[str, object] | None = None, *, fail_open: bool = False
    ) -> Any:
        def open_key(*_args: Any, **_kwargs: Any) -> _KeyCtx:
            if fail_open:
                raise OSError("clé absente")
            return _KeyCtx(values or {})

        def query(key: _KeyCtx, name: str) -> tuple[object, int]:
            if name not in key.values:
                raise OSError("valeur absente")
            return key.values[name], 3

        return SimpleNamespace(
            KEY_READ=0x20019,
            KEY_WOW64_64KEY=0x100,
            HKEY_LOCAL_MACHINE=1,
            OpenKey=open_key,
            QueryValueEx=query,
        )

    monkeypatch.setattr(machine_info.sys, "platform", "win32")
    desc = "AMD Radeon RX 7900"
    binary_mem = (16 * 1024**3).to_bytes(8, "little")
    monkeypatch.setattr(
        machine_info,
        "winreg",
        make_reg(
            {
                "DriverDesc": desc,
                "HardwareInformation.qwMemorySize": binary_mem,
            }
        ),
    )
    assert machine_info._read_driver_key_info(r"{cls}\0000") == (
        desc,
        16 * 1024**3,
    )

    monkeypatch.setattr(
        machine_info,
        "winreg",
        make_reg(
            {
                "DriverDesc": desc,
                "HardwareInformation.qwMemorySize": 8 * 1024**3,
            }
        ),
    )
    assert machine_info._read_driver_key_info(r"{cls}\0000") == (
        desc,
        8 * 1024**3,
    )

    monkeypatch.setattr(
        machine_info,
        "winreg",
        make_reg(
            {
                "DriverDesc": desc,
                "HardwareInformation.qwMemorySize": b"\x00" * 8,
            }
        ),
    )
    assert machine_info._read_driver_key_info(r"{cls}\0000") == (desc, None)

    monkeypatch.setattr(
        machine_info, "winreg", make_reg({"DriverDesc": desc})
    )
    assert machine_info._read_driver_key_info(r"{cls}\0000") == (desc, None)

    monkeypatch.setattr(
        machine_info, "winreg", make_reg(fail_open=True)
    )
    assert machine_info._read_driver_key_info(r"{cls}\0000") == (None, None)


def test_virtual_os_gpus_deprioritized_and_metashape_order_preserved() -> None:
    names = (
        "Microsoft Remote Display Adapter",
        "NVIDIA GeForce RTX 4080",
        "Parsec Virtual Display Adapter",
    )
    info_os = _make_cpu_info(
        gpus=tuple(GpuInfo(name) for name in names), gpu_source="os"
    )
    line_os = format_machine_summary(info_os)
    assert (
        "GPU (vus par Windows) : NVIDIA GeForce RTX 4080" in line_os
    )
    assert line_os.index(names[1]) < line_os.index(names[0])
    tip_os = format_machine_tooltip(info_os)
    positions = [tip_os.index(name) for name in (names[1], names[0], names[2])]
    assert positions == sorted(positions)

    info_ms = _make_cpu_info(
        gpus=tuple(GpuInfo(name, enabled=True) for name in names),
        gpu_source="metashape",
        gpu_mask=0b111,
    )
    line_ms = format_machine_summary(info_ms)
    assert line_ms.index(names[0]) < line_ms.index(names[1])
    tip_ms = format_machine_tooltip(info_ms)
    assert tip_ms.index(names[0]) < tip_ms.index(names[1])


def test_run_probe_headless_resolves_relative_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.services.metashape_helpers import FakeProcess

    captured: dict[str, Any] = {}
    proc = FakeProcess(output="ok", returncode=0)
    proc.poll_value = 0

    def fake_popen(command: list[str], **kwargs: Any) -> FakeProcess:
        captured.update(command=command, kwargs=kwargs)
        return proc

    monkeypatch.setattr(machine_info.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(machine_info.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.chdir(tmp_path)
    res = machine_info._run_probe_headless(
        Path("bin/metashape.exe"), Path("s.py"), 5.0
    )
    assert res.error is None
    command = captured["command"]
    assert command[0] == str(tmp_path / "bin" / "metashape.exe")
    assert Path(command[0]).is_absolute() and command[0].endswith("metashape.exe")
    assert command[1] == "-r"
    assert Path(command[2]).is_absolute()
    assert command[2] == str(tmp_path / "s.py")
    assert captured["kwargs"]["cwd"] == str(tmp_path)


def test_collect_metashape_gpus_timeout_message_normalizes_invalid_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(metashape_launcher, "is_standard_edition", lambda _e: False)
    monkeypatch.setattr(metashape_launcher, "is_metashape_running", lambda: False)
    seen: list[float] = []

    def fake_timeout(
        _exe: Path, _script: Path, timeout: float, **_kw: Any
    ) -> ProbeRunResult:
        seen.append(timeout)
        return ProbeRunResult(timed_out=True, returncode=-15)

    monkeypatch.setattr(machine_info, "_run_probe_headless", fake_timeout)
    for bad_timeout in (float("nan"), -5, float("inf"), 0, True):
        snap = collect_metashape_gpus(
            Path("metashape.exe"), timeout_seconds=bad_timeout
        )
        note = snap.error_note or ""
        assert "45 s" in note
        assert "nan" not in note.lower()
        assert "-5" not in note
    assert seen and all(t == DEFAULT_PROBE_TIMEOUT_SECONDS for t in seen)


def test_read_real_probe_process_bounds_output_and_keeps_marker() -> None:
    marker = (
        PROBE_SUMMARY_PREFIX
        + '{"gpus": [{"name": "Early GPU"}], "gpu_mask": 1}'
    )
    code = (
        f"print({marker!r}, flush=True)\n"
        "for _ in range(3000):\n"
        "    print('x' * 1000)\n"
    )
    proc = _spawn_real_python(code)
    res = machine_info._read_real_probe_process(proc, 20.0, None)
    snap = parse_metashape_gpu_output(res.output)
    assert snap is not None and snap.available
    assert snap.gpus and snap.gpus[0].name == "Early GPU"
    assert len(res.output) < 3 * 1024 * 1024
    assert proc.poll() is not None


def test_non_windows_formatting_avoids_hardcoded_windows_temp_labels() -> None:
    info = _make_cpu_info(
        os_label="Linux 6.8.0 64 bits",
        gpu_source="os",
        gpus=(GpuInfo("GPU Linux"),),
    )
    line = format_machine_summary(info)
    assert "vus par Linux" in line
    assert "vus par Windows" not in line
    tip = format_machine_tooltip(info)
    assert "Linux" in tip
    assert "%TEMP%" not in tip
    assert "TEMP" in tip
