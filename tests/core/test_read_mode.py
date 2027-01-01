"""Tests du module pur de résolution du contrôle de lecture (``core/read_mode.py``)."""

from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import FrozenInstanceError
from typing import Any, cast

import pytest

from core import read_mode
from core.read_mode import (
    AUTO_FULL_BUDGET_SECONDS,
    DECODE_BYTES_PER_PIXEL,
    DRAFT_CPU_WORK_DIVISOR,
    DRAFT_FILE_TYPES,
    FALLBACK_DIMENSION_PIXELS,
    ReadCheckDecision,
    ReadCheckFile,
    resolve_read_check_mode,
)
from readers import image_reader
from readers.image_reader import DecodeMemoryBudget

_BUDGET_BYTES = 2048 * 1024 * 1024


def _resolve(
    files: Any,
    *,
    configured: Any = "auto",
    max_workers: int = 8,
    max_decode_memory_bytes: int = _BUDGET_BYTES,
    max_image_pixels: int | None = None,
    cpu_count: int | None = 8,
) -> ReadCheckDecision:
    return resolve_read_check_mode(
        files,
        configured=configured,
        max_workers=max_workers,
        max_decode_memory_bytes=max_decode_memory_bytes,
        max_image_pixels=max_image_pixels,
        cpu_count=cpu_count,
    )


def _file(
    *,
    size_bytes: Any = 0,
    file_type: Any = "PNG",
    width: Any = 4000,
    height: Any = 3000,
) -> ReadCheckFile:
    return ReadCheckFile(
        size_bytes=cast(Any, size_bytes),
        file_type=cast(Any, file_type),
        width=cast(Any, width),
        height=cast(Any, height),
    )


# ---------------------------------------------------------------------------
# Immuabilité et slots
# ---------------------------------------------------------------------------


def test_read_check_file_is_frozen_and_slotted() -> None:
    entry = ReadCheckFile(size_bytes=1, file_type="JPEG", width=10, height=10)
    assert not hasattr(entry, "__dict__")
    with pytest.raises(FrozenInstanceError):
        entry.size_bytes = 2  # type: ignore[misc]


def test_read_check_decision_is_frozen_and_slotted() -> None:
    decision = _resolve([])
    assert not hasattr(decision, "__dict__")
    with pytest.raises(FrozenInstanceError):
        decision.effective = "header"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Dataset vide et frontière exacte du budget
# ---------------------------------------------------------------------------


def _empty_generator() -> Iterator[ReadCheckFile]:
    yield from ()


@pytest.mark.parametrize(
    "files",
    [[], iter([]), _empty_generator()],
    ids=["empty-list", "empty-iterator", "empty-generator"],
)
def test_empty_dataset_resolves_full_below_budget(files: Any) -> None:
    decision = _resolve(files, configured="auto")
    assert decision.effective == "full"
    assert decision.reason == "auto_cost_below_budget"
    assert decision.configured == "auto"
    assert decision.pixel_file_count == 0
    assert decision.unknown_dimensions_count == 0
    assert decision.estimated_full_seconds == 0.0
    assert decision.budget_seconds == AUTO_FULL_BUDGET_SECONDS


def test_auto_boundary_is_strictly_above_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = [_file(size_bytes=6 * 1024 * 1024, file_type="JPEG", width=8000, height=6000)]
    reference = _resolve(files, configured="auto")
    t0 = reference.estimated_full_seconds
    assert t0 > 0.0

    monkeypatch.setattr(read_mode, "AUTO_FULL_BUDGET_SECONDS", t0)
    at_budget = _resolve(files, configured="auto")
    assert at_budget.effective == "full"
    assert at_budget.reason == "auto_cost_below_budget"
    assert at_budget.budget_seconds == t0

    monkeypatch.setattr(read_mode, "AUTO_FULL_BUDGET_SECONDS", math.nextafter(t0, 0.0))
    below_budget = _resolve(files, configured="auto")
    assert below_budget.effective == "header"
    assert below_budget.reason == "auto_cost_above_budget"

    monkeypatch.setattr(read_mode, "AUTO_FULL_BUDGET_SECONDS", math.nextafter(t0, float("inf")))
    above_budget = _resolve(files, configured="auto")
    assert above_budget.effective == "full"
    assert above_budget.reason == "auto_cost_below_budget"


# ---------------------------------------------------------------------------
# Modes explicites
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["full", "header"])
@pytest.mark.parametrize("scale", [1, 1000], ids=["small", "huge"])
def test_explicit_modes_are_forced(mode: str, scale: int) -> None:
    files = [_file(size_bytes=6 * 1024 * 1024, file_type="JPEG", width=8000, height=6000)] * scale
    decision = _resolve(files, configured=mode, max_workers=1, cpu_count=1)
    assert decision.configured == mode
    assert decision.effective == mode
    assert decision.reason == "explicit"
    assert decision.pixel_file_count == scale
    assert decision.estimated_full_seconds > 0.0
    assert decision.budget_seconds == AUTO_FULL_BUDGET_SECONDS


# ---------------------------------------------------------------------------
# Draft JPEG / MPO
# ---------------------------------------------------------------------------


def test_draft_jpeg_divides_cpu_work_by_configured_divisor() -> None:
    jpeg = _resolve([_file(file_type="JPEG", width=4000, height=3000)])
    png = _resolve([_file(file_type="PNG", width=4000, height=3000)])
    assert jpeg.estimated_full_seconds == pytest.approx(
        png.estimated_full_seconds / DRAFT_CPU_WORK_DIVISOR
    )
    assert png.estimated_full_seconds / jpeg.estimated_full_seconds == pytest.approx(
        DRAFT_CPU_WORK_DIVISOR
    )


@pytest.mark.parametrize("file_type", [" jpeg ", "MPO", "mpo", "Mpo"])
def test_draft_accepts_case_and_whitespace(file_type: str) -> None:
    decision = _resolve([_file(file_type=file_type, width=4000, height=3000)])
    reference = _resolve([_file(file_type="JPEG", width=4000, height=3000)])
    assert decision.estimated_full_seconds == pytest.approx(reference.estimated_full_seconds)


@pytest.mark.parametrize(
    "file_type",
    ["PNG", "TIFF", "BMP", "WEBP", None, "", "   ", 42],
    ids=["png", "tiff", "bmp", "webp", "none", "empty", "spaces", "int"],
)
def test_non_draft_types_keep_full_decode_work(file_type: Any) -> None:
    decision = _resolve([_file(file_type=file_type, width=4000, height=3000)])
    reference = _resolve([_file(file_type="PNG", width=4000, height=3000)])
    assert decision.estimated_full_seconds == pytest.approx(reference.estimated_full_seconds)


# ---------------------------------------------------------------------------
# Pression mémoire, slots et parallélisme
# ---------------------------------------------------------------------------


def test_memory_saturation_forces_one_slot() -> None:
    # 160 Mpx → 1,28 Go de décodage > budget/2 (1,07 Go) → slots = 1.
    saturated = _resolve([_file(width=16000, height=10000)])
    assert saturated.estimated_full_seconds == pytest.approx(160.0 / 10.0)
    # Même fichier avec un budget permettant 4 décodages simultanés : 4 slots.
    roomy = _resolve(
        [_file(width=16000, height=10000)],
        max_decode_memory_bytes=160_000_000 * 8 * 4,
    )
    assert roomy.estimated_full_seconds == pytest.approx(160.0 / 10.0 / 4)


def test_memory_at_or_above_budget_forces_one_slot() -> None:
    # 400 Mpx → 3,2 Go > budget 2,0 GiB → budget // mem = 0 → slots = 1.
    decision = _resolve([_file(width=20000, height=20000)])
    assert decision.estimated_full_seconds == pytest.approx(400.0 / 10.0)


def test_light_file_uses_all_effective_workers() -> None:
    decision = _resolve([_file(width=4000, height=3000)])
    assert decision.estimated_full_seconds == pytest.approx(12.0 / 10.0 / 8)


def test_draft_jpeg_memory_is_evaluated_at_draft_scale() -> None:
    # 200 Mpx JPEG draft : décodage à 1/8 linéaire (3,125 Mpx décodés), mémoire
    # réservée sur la taille draftée (alignée sur DecodeMemoryBudget) → slots = 8.
    decision = _resolve([_file(file_type="JPEG", width=20000, height=10000)])
    assert decision.estimated_full_seconds == pytest.approx(200.0 / 4.0 / 10.0 / 8)
    non_draft = _resolve([_file(file_type="TIFF", width=20000, height=10000)])
    assert non_draft.estimated_full_seconds == pytest.approx(200.0 / 10.0)


def test_draft_memory_matches_image_reader_budget_estimate(
    make_jpeg,
) -> None:
    from PIL import Image

    from readers.image_reader import read_image

    budget = DecodeMemoryBudget(_BUDGET_BYTES)
    class _SpyBudget(DecodeMemoryBudget):
        def __init__(self, max_bytes: int) -> None:
            super().__init__(max_bytes)
            self.events: list[int] = []

        def acquire(self, estimate: int) -> bool:
            self.events.append(estimate)
            return super().acquire(estimate)

    for width, height in [(640, 480), (160, 120), (4000, 3000), (120, 900), (9, 7)]:
        photo = make_jpeg(f"align_{width}_{height}.jpg", size=(width, height))
        with Image.open(photo) as im:
            im.draft("RGB", (max(1, width // 8), max(1, height // 8)))
            drafted_size = im.size
        expected_mem = budget.estimate_bytes(*drafted_size)
        model_mem = max(
            read_mode.DECODE_BYTES_PER_PIXEL,
            read_mode.DECODE_BYTES_PER_PIXEL
            * read_mode._draft_decoded_pixels(width, height),
        )
        assert model_mem == expected_mem

        spy_budget = _SpyBudget(_BUDGET_BYTES)
        assert read_image(photo, "full", spy_budget).decoded is True
        assert spy_budget.events == [expected_mem]


def test_max_workers_scales_decode_only_until_memory_saturation() -> None:
    light = [_file(width=4000, height=3000)]
    one = _resolve(light, max_workers=1).estimated_full_seconds
    four = _resolve(light, max_workers=4).estimated_full_seconds
    eight = _resolve(light, max_workers=8).estimated_full_seconds
    assert one == pytest.approx(12.0 / 10.0)
    assert four == pytest.approx(one / 4)
    assert eight == pytest.approx(one / 8)

    heavy = [_file(width=16000, height=10000)]
    heavy_one = _resolve(heavy, max_workers=1).estimated_full_seconds
    heavy_four = _resolve(heavy, max_workers=4).estimated_full_seconds
    heavy_eight = _resolve(heavy, max_workers=8).estimated_full_seconds
    assert heavy_one == pytest.approx(160.0 / 10.0)
    assert heavy_four == pytest.approx(heavy_one)
    assert heavy_eight == pytest.approx(heavy_one)


def test_io_cost_is_not_parallelized() -> None:
    size_one_mib = 1024 * 1024
    files = [_file(size_bytes=size_one_mib, file_type="PNG", width=4000, height=3000)]
    with_io = _resolve(files, max_workers=8).estimated_full_seconds
    without_io = _resolve(
        [_file(size_bytes=0, file_type="PNG", width=4000, height=3000)],
        max_workers=8,
    ).estimated_full_seconds
    assert with_io - without_io == pytest.approx(1.0 / 400.0)


# ---------------------------------------------------------------------------
# Plafond cpu_count
# ---------------------------------------------------------------------------


def test_cpu_count_caps_effective_workers() -> None:
    files = [_file(width=4000, height=3000)]
    capped = _resolve(files, max_workers=16, cpu_count=4)
    reference = _resolve(files, max_workers=4, cpu_count=4)
    assert capped.estimated_full_seconds == pytest.approx(reference.estimated_full_seconds)


def test_cpu_count_none_does_not_cap() -> None:
    files = [_file(width=4000, height=3000)]
    uncapped = _resolve(files, max_workers=16, cpu_count=None)
    capped = _resolve(files, max_workers=4, cpu_count=4)
    assert uncapped.estimated_full_seconds == pytest.approx(12.0 / 10.0 / 16)
    assert uncapped.estimated_full_seconds < capped.estimated_full_seconds
    assert uncapped.estimated_full_seconds == pytest.approx(
        _resolve(files, max_workers=16, cpu_count=16).estimated_full_seconds
    )


@pytest.mark.parametrize("bad_cpu", [True, False, 0, -1, 1.5, "4"])
def test_invalid_cpu_count_raises_value_error(bad_cpu: Any) -> None:
    with pytest.raises(ValueError):
        _resolve([], cpu_count=bad_cpu)


# ---------------------------------------------------------------------------
# Dimensions invalides et repli 12 Mpx
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("width", "height"),
    [
        (None, 3000),
        (3000, None),
        (0, 3000),
        (3000, 0),
        (-10, 3000),
        (3000, -10),
        (True, 3000),
        (3000, False),
        (12.5, 3000),
        ("4000", 3000),
        (3000, "3000"),
        (None, None),
        (False, None),
        (True, None),
    ],
)
def test_invalid_dimensions_use_fallback_without_exception(
    width: Any, height: Any
) -> None:
    decision = _resolve([_file(width=width, height=height)])
    assert decision.unknown_dimensions_count == 1
    assert decision.pixel_file_count == 1
    expected = (FALLBACK_DIMENSION_PIXELS / 1_000_000) / 10.0 / 8
    assert decision.estimated_full_seconds == pytest.approx(expected)


def test_fallback_dimensions_match_12_mpx_cost() -> None:
    invalid = _resolve([_file(width=None, height=None)])
    valid = _resolve([_file(width=4000, height=3000)])
    assert invalid.unknown_dimensions_count == 1
    assert valid.unknown_dimensions_count == 0
    assert invalid.estimated_full_seconds == pytest.approx(valid.estimated_full_seconds)


def test_unknown_dimensions_counted_once_per_file() -> None:
    decision = _resolve(
        [
            _file(width=True, height=None),
            _file(width=None, height=None),
            _file(width=4000, height=3000),
        ]
    )
    assert decision.pixel_file_count == 3
    assert decision.unknown_dimensions_count == 2


def test_fallback_dimensions_are_not_treated_as_bomb() -> None:
    with_low_limit = _resolve(
        [_file(width=None, height=None)], max_image_pixels=1_000
    )
    without_limit = _resolve([_file(width=None, height=None)], max_image_pixels=None)
    assert with_low_limit.unknown_dimensions_count == 1
    assert with_low_limit.estimated_full_seconds > 0.0
    assert with_low_limit.estimated_full_seconds == pytest.approx(
        without_limit.estimated_full_seconds
    )


@pytest.mark.parametrize("bad_size", [True, False, -100, None, 12.5, "100"])
def test_invalid_size_bytes_count_as_zero_io_without_exception(bad_size: Any) -> None:
    decision = _resolve([_file(size_bytes=bad_size, width=4000, height=3000)])
    assert decision.unknown_dimensions_count == 0
    expected = (12.0 / 10.0) / 8
    assert decision.estimated_full_seconds == pytest.approx(expected)


# ---------------------------------------------------------------------------
# Grands entiers et finitude
# ---------------------------------------------------------------------------


def test_huge_values_stay_finite() -> None:
    decision = _resolve(
        [_file(size_bytes=10**300, width=10**200, height=10**200)],
        max_image_pixels=None,
    )
    assert math.isfinite(decision.estimated_full_seconds)
    assert decision.estimated_full_seconds >= 0.0
    assert decision.unknown_dimensions_count == 0


def test_huge_values_with_bomb_limit_stay_finite() -> None:
    decision = _resolve(
        [_file(size_bytes=10**300, width=10**200, height=10**200)],
        max_image_pixels=250_000_000,
    )
    assert math.isfinite(decision.estimated_full_seconds)
    assert decision.estimated_full_seconds == pytest.approx(10**15 / (400 * 1024 * 1024))


# ---------------------------------------------------------------------------
# Seuil anti-bombe
# ---------------------------------------------------------------------------


def test_bomb_threshold_is_strictly_above_twice_max_pixels() -> None:
    max_pixels = 1_000_000
    # pixels = 2 * max_pixels + 1 → rejeté comme bombe : seule l'I/O est comptée.
    bomb = _resolve(
        [_file(size_bytes=400 * 1024 * 1024, width=2_000_001, height=1)],
        max_image_pixels=max_pixels,
    )
    assert bomb.estimated_full_seconds == pytest.approx(1.0)
    # pixels = 2 * max_pixels → décodage compté.
    under = _resolve(
        [_file(size_bytes=400 * 1024 * 1024, width=2_000_000, height=1)],
        max_image_pixels=max_pixels,
    )
    assert under.estimated_full_seconds > 1.0
    assert under.estimated_full_seconds == pytest.approx(1.0 + 2.0 / 10.0 / 8)


def test_bomb_limit_none_disables_rejection() -> None:
    decision = _resolve(
        [_file(width=2_000_001, height=1)],
        max_image_pixels=None,
    )
    assert decision.estimated_full_seconds > 0.0


# ---------------------------------------------------------------------------
# Valeur configurée inconnue ou non-str
# ---------------------------------------------------------------------------


class _FakeConfigured:
    def __str__(self) -> str:
        return "header"


@pytest.mark.parametrize(
    ("configured", "expected_configured"),
    [
        ("partial", "partial"),
        ("AUTO", "AUTO"),
        (" full ", " full "),
        ("", ""),
        (None, "None"),
        (42, "42"),
        (_FakeConfigured(), "header"),
    ],
)
def test_unknown_or_non_str_configured_falls_back_to_full(
    configured: Any, expected_configured: str
) -> None:
    decision = _resolve(
        [_file(size_bytes=10**9, width=20000, height=20000)],
        configured=configured,
        max_workers=1,
        cpu_count=1,
    )
    assert decision.configured == expected_configured
    assert decision.effective == "full"
    assert decision.reason == "unknown_configured_fallback_full"
    assert decision.estimated_full_seconds > 0.0


# ---------------------------------------------------------------------------
# Cohérence avec image_reader / DecodeMemoryBudget
# ---------------------------------------------------------------------------


def test_decode_bytes_per_pixel_matches_decode_memory_budget() -> None:
    assert DECODE_BYTES_PER_PIXEL == DecodeMemoryBudget.estimate_bytes(1, 1)


def test_draft_file_types_match_image_reader() -> None:
    assert DRAFT_FILE_TYPES == image_reader._DRAFT_FORMATS


def test_draft_cpu_work_divisor_is_not_pixel_ratio() -> None:
    assert DRAFT_CPU_WORK_DIVISOR != image_reader._DRAFT_SCALE ** 2


# ---------------------------------------------------------------------------
# Validation des scalaires
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field",
    ["max_workers", "max_decode_memory_bytes"],
)
@pytest.mark.parametrize("bad_value", [True, False, 0, -1, 1.5, "4", None])
def test_invalid_required_scalars_raise_value_error(field: str, bad_value: Any) -> None:
    kwargs: dict[str, Any] = {
        "configured": "auto",
        "max_workers": 8,
        "max_decode_memory_bytes": _BUDGET_BYTES,
    }
    kwargs[field] = bad_value
    with pytest.raises(ValueError):
        resolve_read_check_mode([], **kwargs)


@pytest.mark.parametrize(
    "field",
    ["max_image_pixels", "cpu_count"],
)
@pytest.mark.parametrize("bad_value", [True, False, 0, -1, 1.5, "4"])
def test_invalid_optional_scalars_raise_value_error(field: str, bad_value: Any) -> None:
    kwargs: dict[str, Any] = {
        "configured": "auto",
        "max_workers": 8,
        "max_decode_memory_bytes": _BUDGET_BYTES,
    }
    kwargs[field] = bad_value
    with pytest.raises(ValueError):
        resolve_read_check_mode([], **kwargs)


def test_optional_scalars_accept_none() -> None:
    decision = _resolve([], max_image_pixels=None, cpu_count=None)
    assert decision.effective == "full"


# ---------------------------------------------------------------------------
# Itérable en un seul passage et exemples calibrés
# ---------------------------------------------------------------------------


def test_files_iterable_is_consumed_once() -> None:
    consumed: list[int] = []

    def generator() -> Any:
        for index in range(3):
            consumed.append(index)
            yield _file(width=4000, height=3000)

    decision = _resolve(generator())
    assert consumed == [0, 1, 2]
    assert decision.pixel_file_count == 3


def test_calibrated_examples_match_plan() -> None:
    assert AUTO_FULL_BUDGET_SECONDS == 30.0
    six_mib = 6 * 1024 * 1024
    jpeg_24 = [_file(size_bytes=six_mib, file_type="JPEG", width=6000, height=4000)]
    per_file = _resolve(jpeg_24).estimated_full_seconds
    assert per_file == pytest.approx(0.090)
    assert _resolve(jpeg_24 * 150).estimated_full_seconds == pytest.approx(13.5)
    assert _resolve(jpeg_24 * 150).effective == "full"
    assert _resolve(jpeg_24 * 200).estimated_full_seconds == pytest.approx(18.0)
    assert _resolve(jpeg_24 * 200).effective == "full"
    assert _resolve(jpeg_24 * 350).estimated_full_seconds == pytest.approx(31.5)
    assert _resolve(jpeg_24 * 350).effective == "header"

    png_24 = [_file(size_bytes=25 * 1024 * 1024, file_type="PNG", width=6000, height=4000)]
    assert _resolve(png_24 * 40).estimated_full_seconds == pytest.approx(14.5)
    assert _resolve(png_24 * 40).effective == "full"
    assert _resolve(png_24 * 50).estimated_full_seconds == pytest.approx(18.125)
    assert _resolve(png_24 * 50).effective == "full"
    assert _resolve(png_24 * 80).estimated_full_seconds == pytest.approx(29.0)
    assert _resolve(png_24 * 80).effective == "full"
    assert _resolve(png_24 * 85).estimated_full_seconds == pytest.approx(30.8125)
    assert _resolve(png_24 * 85).effective == "header"

    tiff = [_file(size_bytes=900 * 1024 * 1024, file_type="TIFF", width=30000, height=10000)]
    tiff_decision = _resolve(tiff)
    assert tiff_decision.estimated_full_seconds == pytest.approx(32.25)
    assert tiff_decision.effective == "header"
    assert tiff_decision.reason == "auto_cost_above_budget"
