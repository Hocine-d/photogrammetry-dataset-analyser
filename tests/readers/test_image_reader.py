"""Tests pour ``readers.image_reader`` (modes, retries, erreurs et budget)."""

from __future__ import annotations

import errno
import logging
import threading
import warnings
from pathlib import Path

import pytest
from PIL import Image, ImageFile, UnidentifiedImageError

from readers import image_reader
from readers.image_reader import (
    _MAX_ERROR_LENGTH,
    _PRIVATE_WARNINGS,
    LOCK_RETRIES,
    LOCK_RETRY_DELAY_S,
    BudgetMetrics,
    DecodeMemoryBudget,
    PillowReadResult,
    _capture_decompression_bomb_warnings,
    _open_path_for_pillow,
    _short_error,
    configure_pillow_limits,
    read_image,
)


class _RecordingBudget(DecodeMemoryBudget):
    """Budget instrumenté enregistrant chaque couple ``acquire``/``release``."""

    def __init__(self, max_bytes: int) -> None:
        super().__init__(max_bytes)
        self.events: list[tuple[str, int, bool | None]] = []

    def acquire(self, estimate: int) -> bool:
        alone = super().acquire(estimate)
        self.events.append(("acquire", estimate, alone))
        return alone

    def release(self, estimate: int, alone: bool = False) -> None:
        self.events.append(("release", estimate, alone))
        super().release(estimate, alone)


# ---------------------------------------------------------------------------
# Modes de lecture (full, draft, header) et fichiers invalides
# ---------------------------------------------------------------------------


def test_read_image_full_jpeg_uses_draft_and_preserves_original_dimensions(
    make_jpeg, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = make_jpeg("large.jpg", size=(160, 120), fmt="JPEG")
    draft_calls: list[tuple[str, tuple[int, int]]] = []
    orig_open = Image.open

    def spy_open(fp, *args, **kwargs):
        img = orig_open(fp, *args, **kwargs)
        orig_draft = img.draft

        def spy_draft(mode, size):
            draft_calls.append((mode, size))
            return orig_draft(mode, size)

        img.draft = spy_draft  # type: ignore[method-assign]
        return img

    monkeypatch.setattr(image_reader.Image, "open", spy_open)

    result = read_image(photo, read_check_mode="full", draft=True)

    assert result == PillowReadResult(
        format="JPEG",
        width=160,
        height=120,
        decoded=True,
        error=None,
        bomb_warning=False,
    )
    assert draft_calls == [("RGB", (20, 15))]


def test_read_image_draft_false_and_png_do_not_call_draft(
    make_jpeg, monkeypatch: pytest.MonkeyPatch
) -> None:
    jpg = make_jpeg("nodraft.jpg", size=(80, 64), fmt="JPEG")
    png = make_jpeg("img.png", size=(80, 64), fmt="PNG")
    draft_calls: list[tuple] = []
    orig_open = Image.open

    def spy_open(fp, *args, **kwargs):
        img = orig_open(fp, *args, **kwargs)
        img.draft = lambda *a, **kw: draft_calls.append(a)  # type: ignore[method-assign]
        return img

    monkeypatch.setattr(image_reader.Image, "open", spy_open)

    res_jpg = read_image(jpg, read_check_mode="full", draft=False)
    res_png = read_image(png, read_check_mode="full", draft=True)

    assert res_jpg.decoded is True and res_jpg.format == "JPEG"
    assert (res_jpg.width, res_jpg.height) == (80, 64)
    assert res_png.decoded is True and res_png.format == "PNG"
    assert (res_png.width, res_png.height) == (80, 64)
    assert draft_calls == []


def test_read_image_header_mode_verifies_without_loading_or_budget(
    make_jpeg, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = make_jpeg("hdr.jpg", size=(96, 48), fmt="JPEG")
    actions: list[str] = []
    orig_open = Image.open

    def spy_open(fp, *args, **kwargs):
        img = orig_open(fp, *args, **kwargs)
        orig_verify = img.verify
        orig_load = img.load

        def spy_verify():
            actions.append("verify")
            return orig_verify()

        def spy_load():
            actions.append("load")
            return orig_load()

        img.verify = spy_verify  # type: ignore[method-assign]
        img.load = spy_load  # type: ignore[method-assign]
        img.draft = lambda *a, **kw: actions.append("draft")  # type: ignore[method-assign]
        return img

    monkeypatch.setattr(image_reader.Image, "open", spy_open)
    budget = _RecordingBudget(10_000_000)

    result = read_image(photo, read_check_mode="header", budget=budget, draft=True)

    assert result == PillowReadResult(
        format="JPEG",
        width=96,
        height=48,
        decoded=True,
        error=None,
        bomb_warning=False,
    )
    assert actions == ["verify"]
    assert budget.events == []


def test_read_image_unknown_mode_logs_warning_and_falls_back_to_full(
    make_jpeg, caplog: pytest.LogCaptureFixture
) -> None:
    photo = make_jpeg("fallback.jpg", size=(32, 24))
    with caplog.at_level(logging.WARNING, logger="readers.image_reader"):
        result = read_image(photo, read_check_mode="bogus")

    assert result.decoded is True
    assert (result.width, result.height) == (32, 24)
    assert any("read_check_mode non reconnu" in r.getMessage() for r in caplog.records)


def test_read_image_truncated_and_unidentified_fail_cleanly(
    make_jpeg, make_corrupt_file
) -> None:
    valid_jpg = make_jpeg("source.jpg", size=(120, 80))
    raw = valid_jpg.read_bytes()
    truncated = make_corrupt_file("truncated.jpg", content=raw[: len(raw) // 2])
    invalid = make_corrupt_file("corrupt.jpg", content=b"not-an-image")

    res_trunc = read_image(truncated, read_check_mode="full")
    res_invalid = read_image(invalid, read_check_mode="full")

    assert ImageFile.LOAD_TRUNCATED_IMAGES is False
    assert res_trunc.decoded is False
    assert res_trunc.format is None
    assert res_trunc.width is None and res_trunc.height is None
    assert res_trunc.error is not None
    assert res_trunc.bomb_warning is False

    assert res_invalid.decoded is False
    assert (
        res_invalid.error
        == "UnidentifiedImageError: format non reconnu ou fichier corrompu"
    )
    assert str(invalid.parent) not in res_invalid.error


def test_read_image_invalid_dimensions_fails(
    make_jpeg, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = make_jpeg("zero_dim.jpg", size=(40, 40))

    class _FakeImg:
        format = "JPEG"
        size = (0, 40)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def draft(self, *_args):
            return None

        def load(self):
            return None

    monkeypatch.setattr(image_reader.Image, "open", lambda *_a, **_kw: _FakeImg())

    result = read_image(photo, read_check_mode="full")
    assert result.decoded is False
    assert result.error is not None
    assert "Dimensions d'image invalides" in result.error


# ---------------------------------------------------------------------------
# Reprises sur erreur, erreurs non réessayables et masquage des chemins
# ---------------------------------------------------------------------------


def test_read_image_retries_permission_error_then_succeeds(
    make_jpeg, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = make_jpeg("locked_once.jpg", size=(32, 32))
    sleeps: list[float] = []
    attempts = 0
    orig_read_once = image_reader._read_once

    def flaky_read_once(path, mode, budget, draft=True):
        nonlocal attempts
        attempts += 1
        if attempts < LOCK_RETRIES:
            raise PermissionError("locked")
        return orig_read_once(path, mode, budget, draft)

    monkeypatch.setattr(image_reader, "_read_once", flaky_read_once)
    monkeypatch.setattr(image_reader.time, "sleep", sleeps.append)

    result = read_image(photo)

    assert result.decoded is True
    assert attempts == LOCK_RETRIES
    assert sleeps == [LOCK_RETRY_DELAY_S] * (LOCK_RETRIES - 1)


def test_read_image_permission_error_exhausted_returns_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = tmp_path / "locked.jpg"
    sleeps: list[float] = []
    monkeypatch.setattr(
        image_reader,
        "_read_once",
        lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("still locked")),
    )
    monkeypatch.setattr(image_reader.time, "sleep", sleeps.append)

    result = read_image(photo)

    assert result == PillowReadResult(
        format=None,
        width=None,
        height=None,
        decoded=False,
        error="fichier verrouillé ou inaccessible",
        bomb_warning=False,
    )
    assert sleeps == [LOCK_RETRY_DELAY_S] * (LOCK_RETRIES - 1)


def test_read_image_missing_and_directory_errors_do_not_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(image_reader.time, "sleep", sleeps.append)

    missing = read_image(tmp_path / "missing.jpg")
    assert missing.decoded is False
    assert missing.error == "erreur d'accès : FileNotFoundError"
    assert sleeps == []

    for exc_cls in (IsADirectoryError, NotADirectoryError):
        monkeypatch.setattr(
            image_reader,
            "_read_once",
            lambda *_a, _cls=exc_cls, **_kw: (_ for _ in ()).throw(_cls("invalid")),
        )
        res = read_image(tmp_path / "x.jpg")
        assert res.decoded is False
        assert res.error == f"erreur d'accès : {exc_cls.__name__}"
        assert sleeps == []


def test_read_image_oserror_retryable_vs_non_retryable_and_content_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = tmp_path / "sample.jpg"
    sleeps: list[float] = []
    monkeypatch.setattr(image_reader.time, "sleep", sleeps.append)

    # 1) OSError sans errno ni winerror (erreur de contenu Pillow) -> immédiat, pas de retry
    monkeypatch.setattr(
        image_reader,
        "_read_once",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("broken data stream")),
    )
    res_content = read_image(photo)
    assert res_content.decoded is False
    assert res_content.error == "OSError: broken data stream"
    assert sleeps == []

    # 2) OSError avec errno définitif -> immédiat, pas de retry
    monkeypatch.setattr(
        image_reader,
        "_read_once",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.EINVAL, "bad arg")),
    )
    res_definitive = read_image(photo)
    assert res_definitive.decoded is False
    assert res_definitive.error is not None
    assert f"errno={errno.EINVAL}" in res_definitive.error
    assert sleeps == []

    # 3) OSError transitoire avec errno -> réessaye LOCK_RETRIES fois
    attempts = 0

    def transient_error(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        raise OSError(errno.EIO, "transient io")

    monkeypatch.setattr(image_reader, "_read_once", transient_error)
    res_transient = read_image(photo)
    assert res_transient.decoded is False
    assert res_transient.error is not None
    assert f"errno={errno.EIO}" in res_transient.error
    assert attempts == LOCK_RETRIES
    assert sleeps == [LOCK_RETRY_DELAY_S] * (LOCK_RETRIES - 1)


def test_read_image_isolates_invalid_path_type() -> None:
    result = read_image(None)  # type: ignore[arg-type]
    assert result.decoded is False
    assert result.error is not None
    assert "TypeError" in result.error


def test_short_error_sanitizes_paths_lines_and_length(tmp_path: Path) -> None:
    target = tmp_path / "secret_dir" / "photo.jpg"
    target.parent.mkdir(parents=True)

    assert (
        _short_error(UnidentifiedImageError(f"cannot identify {target}"), target)
        == "UnidentifiedImageError: format non reconnu ou fichier corrompu"
    )
    assert _short_error(ValueError("")) == "ValueError"

    msg_with_paths = (
        f"lecture impossible de {target} dans {target.parent}\nligne 2 ignorée"
    )
    cleaned = _short_error(RuntimeError(msg_with_paths), target)
    assert str(target.parent) not in cleaned
    assert "ligne 2" not in cleaned
    assert "photo.jpg" in cleaned
    assert "<dossier>" in cleaned

    huge = _short_error(RuntimeError("x" * 500))
    assert len(huge) == _MAX_ERROR_LENGTH


def test_short_error_ignores_dot_parent_secret_for_relative_path() -> None:
    cleaned = _short_error(
        RuntimeError("échec 1.2.3 sur photo.jpg"), Path("photo.jpg")
    )
    assert cleaned == "RuntimeError: échec 1.2.3 sur photo.jpg"


def test_open_path_for_pillow_windows_long_path_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(image_reader.sys, "platform", "linux")
    p = Path("/tmp/" + "a" * 260 + ".jpg")
    assert _open_path_for_pillow(p) == p

    monkeypatch.setattr(image_reader.sys, "platform", "win32")
    monkeypatch.setattr(image_reader.os.path, "abspath", lambda raw: raw)

    short_win = Path("C:/imgs/a.jpg")
    assert _open_path_for_pillow(short_win) == short_win

    long_drive = "C:\\" + ("d\\" * 130) + "photo.jpg"
    assert len(long_drive) >= 248
    assert str(_open_path_for_pillow(Path(long_drive))) == "\\\\?\\" + long_drive

    long_unc = "\\\\server\\share\\" + ("d\\" * 130) + "photo.jpg"
    assert str(_open_path_for_pillow(Path(long_unc))) == "\\\\?\\UNC\\" + long_unc[2:]

    slash_prefixed = "//?/C:/imgs/photo.jpg"
    assert (
        str(_open_path_for_pillow(Path(slash_prefixed)))
        == "\\\\?\\C:\\imgs\\photo.jpg"
    )


# ---------------------------------------------------------------------------
# Limites Pillow et isolation de DecompressionBombWarning
# ---------------------------------------------------------------------------


def test_configure_pillow_limits_validation_and_effect(
    caplog: pytest.LogCaptureFixture,
) -> None:
    configure_pillow_limits(123_456)
    assert Image.MAX_IMAGE_PIXELS == 123_456

    with caplog.at_level(logging.WARNING, logger="readers.image_reader"):
        configure_pillow_limits(None)
    assert Image.MAX_IMAGE_PIXELS is None
    assert any("explicitement désactivée" in r.getMessage() for r in caplog.records)

    for bad_type in (True, False, 12.5, "100"):
        with pytest.raises(TypeError):
            configure_pillow_limits(bad_type)  # type: ignore[arg-type]

    for bad_val in (0, -10):
        with pytest.raises(ValueError):
            configure_pillow_limits(bad_val)


def test_read_image_captures_decompression_bomb_warning_and_error(
    make_jpeg, caplog: pytest.LogCaptureFixture
) -> None:
    photo = make_jpeg("bomb_test.jpg", size=(64, 48))  # 3072 pixels

    # Entre 1x (2000) et 2x (4000) -> DecompressionBombWarning : décodage poursuivi
    configure_pillow_limits(2000)
    with caplog.at_level(logging.WARNING, logger="readers.image_reader"):
        res_warn = read_image(photo, read_check_mode="full")

    assert res_warn == PillowReadResult(
        format="JPEG",
        width=64,
        height=48,
        decoded=True,
        error=None,
        bomb_warning=True,
    )
    assert any("DecompressionBombWarning" in r.getMessage() for r in caplog.records)

    # Au-delà de 2x (1000 -> seuil erreur 2000 < 3072) -> DecompressionBombError
    configure_pillow_limits(1000)
    res_err = read_image(photo, read_check_mode="full")
    assert res_err.decoded is False
    assert res_err.bomb_warning is False
    assert res_err.error is not None
    assert "DecompressionBombError" in res_err.error


def test_capture_decompression_bomb_warnings_is_thread_isolated_and_restores_warnings() -> None:
    orig_filters = warnings.filters[:]
    orig_sw = warnings.showwarning
    orig_impl = _PRIVATE_WARNINGS._showwarnmsg_impl

    other_warnings: list[Warning] = []

    def custom_sw(message, category, filename, lineno, file=None, line=None):
        other_warnings.append(message)

    warnings.showwarning = custom_sw
    try:
        barrier = threading.Barrier(2)
        results: dict[str, tuple[int, int]] = {}

        def worker(name: str, emit_bomb: bool) -> None:
            with _capture_decompression_bomb_warnings() as bucket:
                barrier.wait(timeout=5)
                if emit_bomb:
                    warnings.warn("trop grande", Image.DecompressionBombWarning, stacklevel=2)
                else:
                    warnings.warn("autre alerte", UserWarning, stacklevel=2)
                barrier.wait(timeout=5)
                results[name] = (
                    len(bucket),
                    sum(
                        1
                        for w in bucket
                        if issubclass(w.category, Image.DecompressionBombWarning)
                    ),
                )

        t1 = threading.Thread(target=worker, args=("bomb", True))
        t2 = threading.Thread(target=worker, args=("clean", False))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        assert results["bomb"] == (1, 1)
        assert results["clean"] == (0, 0)
        assert [str(w) for w in other_warnings] == ["autre alerte"]
        assert warnings.showwarning is custom_sw
        assert _PRIVATE_WARNINGS._showwarnmsg_impl is orig_impl
        assert warnings.filters == orig_filters
    finally:
        warnings.filters = orig_filters
        warnings.showwarning = orig_sw
        _PRIVATE_WARNINGS._showwarnmsg_impl = orig_impl


# ---------------------------------------------------------------------------
# DecodeMemoryBudget
# ---------------------------------------------------------------------------


def test_decode_memory_budget_validation_and_estimates(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with pytest.raises(TypeError):
        DecodeMemoryBudget(True)  # type: ignore[arg-type]

    with caplog.at_level(logging.WARNING, logger="readers.image_reader"):
        clamped = DecodeMemoryBudget(0)
    assert clamped.max_bytes == 1
    assert any("borné à 1 octet" in r.getMessage() for r in caplog.records)

    assert DecodeMemoryBudget.estimate_bytes(None, 10) == 0
    assert DecodeMemoryBudget.estimate_bytes(10, 0) == 0
    assert DecodeMemoryBudget.estimate_bytes(100, 50) == 100 * 50 * 4 * 2

    budget = DecodeMemoryBudget(1000)
    for bad in (-1, True, "10"):
        with pytest.raises(ValueError):
            budget.acquire(bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            budget.release(bad)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError):
        budget.release(10)

    alone = budget.acquire(100)
    assert alone is False
    with pytest.raises(RuntimeError):
        budget.release(100, alone=True)
    budget.release(100, alone=False)

    alone_big = budget.acquire(2000)
    assert alone_big is True
    with pytest.raises(RuntimeError):
        budget.release(2000, alone=False)
    budget.release(2000, alone=True)


def test_decode_memory_budget_bounds_concurrency() -> None:
    budget = DecodeMemoryBudget(100)
    lock = threading.Lock()
    entered = 0
    acquired = 0
    two_acquired = threading.Event()
    release_tasks = threading.Event()

    def task() -> None:
        nonlocal entered, acquired
        alone = budget.acquire(50)
        assert alone is False
        try:
            with lock:
                entered += 1
                acquired += 1
                if acquired == 2:
                    two_acquired.set()
            assert release_tasks.wait(timeout=5)
        finally:
            budget.release(50, alone=False)

    threads = [threading.Thread(target=task) for _ in range(4)]
    for t in threads:
        t.start()
    try:
        assert two_acquired.wait(timeout=5)
    finally:
        release_tasks.set()
    for t in threads:
        t.join(timeout=5)

    metrics = budget.metrics()
    assert isinstance(metrics, BudgetMetrics)
    assert entered == 4
    assert metrics.active_count == 0
    assert metrics.peak_active_count == 2
    assert metrics.over_budget_alone_events == 0


def test_decode_memory_budget_over_budget_alone_and_anti_starvation(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    budget = DecodeMemoryBudget(100)
    order: list[str] = []
    big_blocked = threading.Event()
    small_blocked = threading.Event()
    real_wait = budget._cond.wait

    def observed_wait(timeout=None):
        name = threading.current_thread().name
        if name == "big":
            big_blocked.set()
        elif name == "small":
            small_blocked.set()
        return real_wait(timeout)

    monkeypatch.setattr(budget._cond, "wait", observed_wait)

    alone1 = budget.acquire(40)
    assert alone1 is False

    def big_task() -> None:
        alone2 = budget.acquire(150)
        assert alone2 is True
        try:
            assert budget.metrics().active_count == 1
            order.append("big")
        finally:
            budget.release(150, alone=True)

    def small_task() -> None:
        alone3 = budget.acquire(20)
        assert alone3 is False
        try:
            order.append("small")
        finally:
            budget.release(20, alone=False)

    with caplog.at_level(logging.WARNING, logger="readers.image_reader"):
        t_big = threading.Thread(target=big_task, name="big")
        t_small = threading.Thread(target=small_task, name="small")
        t_big.start()
        assert big_blocked.wait(timeout=5)
        t_small.start()
        assert small_blocked.wait(timeout=5)
        budget.release(40, alone=False)

        t_big.join(timeout=5)
        t_small.join(timeout=5)

    assert order == ["big", "small"]
    metrics = budget.metrics()
    assert metrics.active_count == 0
    assert metrics.over_budget_alone_events == 1
    assert any("traitée sans concurrence" in r.getMessage() for r in caplog.records)


def test_read_image_uses_and_releases_budget_even_when_load_raises(
    make_jpeg, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo_ok = make_jpeg("budget_ok.jpg", size=(64, 48))
    budget = _RecordingBudget(1_000_000)

    res_ok = read_image(photo_ok, read_check_mode="full", budget=budget)
    with Image.open(photo_ok) as im:
        im.draft("RGB", (64 // 8, 48 // 8))
        drafted_size = im.size
    expected_est = budget.estimate_bytes(*drafted_size)
    assert expected_est < budget.estimate_bytes(64, 48)
    assert res_ok.decoded is True
    assert budget.events == [
        ("acquire", expected_est, False),
        ("release", expected_est, False),
    ]
    assert budget.metrics().active_count == 0

    photo_fail = make_jpeg("budget_fail.jpg", size=(64, 48))
    orig_open = Image.open

    def fail_on_load(fp, *args, **kwargs):
        img = orig_open(fp, *args, **kwargs)

        def _raise():
            raise OSError("decode failure")

        img.load = _raise  # type: ignore[method-assign]
        return img

    monkeypatch.setattr(image_reader.Image, "open", fail_on_load)
    budget.events.clear()

    res_fail = read_image(photo_fail, read_check_mode="full", budget=budget)
    assert res_fail.decoded is False
    assert budget.events == [
        ("acquire", expected_est, False),
        ("release", expected_est, False),
    ]
    assert budget.metrics().active_count == 0


def test_read_image_non_draft_budget_uses_full_resolution(
    make_jpeg,
) -> None:
    png = make_jpeg("budget_full.png", size=(80, 60), fmt="PNG")
    budget = _RecordingBudget(10_000_000)
    res = read_image(png, read_check_mode="full", budget=budget)
    expected = budget.estimate_bytes(80, 60)
    assert res.decoded is True
    assert budget.events == [
        ("acquire", expected, False),
        ("release", expected, False),
    ]