"""Tests du dimensionnement de workers et de l'exécution bornée (``core/parallelism.py``)."""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from core import parallelism
from core.parallelism import (
    MachineCapacity,
    map_bounded_ordered,
    resolve_worker_plan,
)

_MIB = 1024 * 1024
_GIB = 1024 * _MIB


def _plan(
    cap: MachineCapacity,
    analysis: dict[str, Any] | None = None,
    exiftool: dict[str, Any] | None = None,
):
    return resolve_worker_plan(
        {"analysis": analysis or {}, "exiftool": exiftool or {}}, capacity=cap
    )


# ---------------------------------------------------------------------------
# Dimensionnement MachineCapacity → WorkerPlan (indépendant de la machine hôte)
# ---------------------------------------------------------------------------


def test_worker_plan_scales_with_available_cpus_and_caps() -> None:
    small = _plan(MachineCapacity(4, 2, 4 * _GIB, 4 * _GIB))
    big = _plan(MachineCapacity(64, 32, 128 * _GIB, 128 * _GIB))
    mid = _plan(MachineCapacity(32, 16, 32 * _GIB, 32 * _GIB))

    assert small.exif_workers == 4  # threads logiques disponibles
    assert small.io_workers == 8
    assert small.pillow_workers == 4

    assert mid.exif_workers == 32  # plafond ExifTool auto
    assert mid.pillow_workers == 32
    assert big.exif_workers == 32
    assert big.io_workers == 32
    assert big.pillow_workers == 64


def test_worker_plan_is_pure_when_capacity_is_injected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        parallelism,
        "detect_capacity",
        lambda: pytest.fail("detect_capacity ne doit pas être appelé"),
    )
    plan = _plan(MachineCapacity(16, 8, 16 * _GIB, 32 * _GIB))
    assert plan.exif_workers == 16
    assert plan.pillow_workers == 16


@pytest.mark.parametrize(
    ("ram_avail", "expected_exif"),
    [
        (10 * _GIB, 10),  # RAM limitante : 10 GiB * 0,25 = 2,5 Go → 10 processus
        (_GIB, 1),  # 1 GiB dispo → 1 seul processus ExifTool (~250 Mo chacun)
        (2 * _GIB, 2),  # 2 GiB dispo → 2 processus
    ],
)
def test_worker_plan_caps_exif_processes_by_available_ram(
    ram_avail: int, expected_exif: int
) -> None:
    plan = _plan(MachineCapacity(16, 8, ram_avail, 32 * _GIB))
    assert plan.exif_workers == expected_exif


def test_worker_plan_explicit_overrides_and_ceilings() -> None:
    cap = MachineCapacity(32, 16, 64 * _GIB, 64 * _GIB)
    explicit_max = _plan(cap, analysis={"max_workers": 4})
    assert explicit_max.io_workers == 4
    assert explicit_max.exif_workers == 4
    assert explicit_max.pillow_workers == 4
    assert explicit_max.strip_workers == 4

    fine = _plan(
        cap,
        analysis={"max_workers": 6, "io_workers": 20},
        exiftool={"read_workers": 10, "write_workers": 3},
    )
    assert fine.io_workers == 6  # borné par max_workers global explicite
    assert fine.exif_workers == 6
    assert fine.strip_workers == 3

    absurd = _plan(cap, analysis={"max_workers": 9999})
    assert absurd.exif_workers <= 64
    assert absurd.pillow_workers <= 256
    assert absurd.io_workers <= 128


def test_worker_plan_decode_budget_respects_user_cap_and_ram() -> None:
    rich = MachineCapacity(16, 8, 64 * _GIB, 64 * _GIB)
    assert _plan(rich).decode_budget_bytes == 2048 * _MIB
    assert _plan(rich, analysis={"max_decode_memory_mb": 128}).decode_budget_bytes == 128 * _MIB

    low_ram = MachineCapacity(8, 4, 2 * _GIB, 8 * _GIB)
    budget = _plan(low_ram).decode_budget_bytes
    assert 256 * _MIB <= budget < 2048 * _MIB


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("analysis", "max_workers", True),
        ("analysis", "max_workers", 0),
        ("analysis", "io_workers", -1),
        ("analysis", "max_decode_memory_mb", False),
        ("exiftool", "read_workers", 0),
        ("exiftool", "write_workers", False),
    ],
)
def test_worker_plan_rejects_invalid_values(
    section: str, key: str, value: Any
) -> None:
    cfg = {section: {key: value}}
    with pytest.raises(ValueError):
        resolve_worker_plan(cfg, capacity=MachineCapacity(8, 4, 16 * _GIB))


def test_detect_capacity_returns_plausible_host_values() -> None:
    cap = parallelism.detect_capacity()
    assert cap.logical_cpus >= 1
    assert cap.physical_cores >= 1
    assert cap.physical_cores <= cap.logical_cpus
    if cap.ram_available_bytes is not None:
        assert cap.ram_available_bytes > 0


@pytest.mark.skipif(sys.platform != "win32", reason="Structure Windows uniquement")
def test_physical_core_count_handles_multiple_processor_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def core_record(masks: list[int]) -> bytes:
        group_stride = ctypes.sizeof(ctypes.c_size_t) + 2 + 6
        fixed = 8 + 24
        size = fixed + len(masks) * group_stride
        raw = bytearray(size)
        ctypes.c_int.from_buffer(raw, 0).value = 0
        ctypes.c_uint32.from_buffer(raw, 4).value = size
        ctypes.c_ushort.from_buffer(raw, 8 + 22).value = len(masks)
        for index, mask in enumerate(masks):
            ctypes.c_size_t.from_buffer(
                raw, fixed + index * group_stride
            ).value = mask
        return bytes(raw)

    class _FakeFunc:
        def __init__(self, fn: Any) -> None:
            self._fn = fn
            self.argtypes: Any = None
            self.restype: Any = None

        def __call__(self, *args: Any) -> Any:
            return self._fn(*args)

    payload = core_record([0b11]) + core_record([0b11, 0b1])

    def get_info(rel: int, buf_ptr: Any, len_ptr: Any) -> int:
        assert rel == 0
        if buf_ptr is None:
            ctypes.cast(len_ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value = len(payload)
            return 0
        ctypes.memmove(ctypes.cast(buf_ptr, ctypes.c_void_p), payload, len(payload))
        ctypes.cast(len_ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value = len(payload)
        return 1

    fake_kernel = SimpleNamespace(
        GetLogicalProcessorInformationEx=_FakeFunc(get_info)
    )
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_k: fake_kernel)
    assert parallelism._physical_core_count(64) == 2


# ---------------------------------------------------------------------------
# map_bounded_ordered
# ---------------------------------------------------------------------------


def test_map_bounded_ordered_preserves_order_and_callbacks_on_caller_thread() -> None:
    caller_ident = threading.get_ident()
    callback_threads: set[int] = set()
    lock = threading.Lock()
    started_count = 0
    completed_count = 0
    max_unreported = 0

    def fn(x: int) -> int:
        nonlocal started_count
        with lock:
            started_count += 1
        time.sleep(0.005 * ((x * 7) % 5))
        return x * x

    def on_complete(_value: int) -> None:
        nonlocal completed_count, max_unreported
        callback_threads.add(threading.get_ident())
        with lock:
            completed_count += 1
            max_unreported = max(max_unreported, started_count - completed_count)

    items = list(range(60))
    result = map_bounded_ordered(
        fn,
        items,
        max_workers=4,
        on_complete=on_complete,
    )
    assert result.cancelled is False
    assert list(result.items) == [x * x for x in items]
    assert callback_threads == {caller_ident}
    # Jamais plus que la fenêtre bornée (2 * workers = 8) de tâches non collectées.
    assert max_unreported <= 8


def test_map_bounded_ordered_window_limits_simultaneous_submissions() -> None:
    """La concurrence réelle reste bornée par max_workers même sur beaucoup d'items."""
    active = 0
    peak = 0
    lock = threading.Lock()

    def slow(x: int) -> int:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.01)
        with lock:
            active -= 1
        return x

    map_bounded_ordered(slow, list(range(200)), max_workers=3, window_factor=2)
    assert peak <= 3


def test_map_bounded_ordered_cancellation_stops_submission_quickly() -> None:
    cancel_event = threading.Event()
    started: list[int] = []
    lock = threading.Lock()

    def slow(x: int) -> int:
        with lock:
            started.append(x)
        time.sleep(0.05)
        if x >= 1:
            cancel_event.set()
        return x

    t0 = time.monotonic()
    result = map_bounded_ordered(
        slow,
        list(range(10_000)),
        max_workers=2,
        cancel_check=cancel_event.is_set,
    )
    elapsed = time.monotonic() - t0
    assert result.cancelled is True
    assert len(started) <= 10
    assert list(result.items) == sorted(result.items)
    assert elapsed < 3.0


def test_map_bounded_ordered_already_cancelled_and_empty_inputs() -> None:
    result = map_bounded_ordered(
        lambda x: x, [1, 2, 3], max_workers=4, cancel_check=lambda: True
    )
    assert result.cancelled is True
    assert result.items == ()

    empty = map_bounded_ordered(
        lambda x: pytest.fail("fn ne doit pas tourner sur vide"),
        [],
        max_workers=4,
    )
    assert empty == (()) or empty.items == ()


@pytest.mark.parametrize("bad_workers", [0, -1, True, 1.5])
def test_map_bounded_ordered_validates_max_workers(bad_workers: Any) -> None:
    with pytest.raises(ValueError):
        map_bounded_ordered(lambda x: x, [1, 2], max_workers=bad_workers)
