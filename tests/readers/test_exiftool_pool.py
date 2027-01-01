"""Tests du pool de sessions ExifTool ``-stay_open`` (``readers/exiftool_pool.py``)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from core.exceptions import ExifToolError, ExifToolTimeoutError
from readers.exiftool_client import StayOpenResult, find_exiftool
from readers.exiftool_pool import ExifToolReadPool


class _ScriptedSession:
    """Session factice dont ``execute`` est piloté par un handler partagé."""

    def __init__(
        self,
        session_id: int,
        handler: Callable[[list[str], _ScriptedSession], StayOpenResult],
        registry: list[_ScriptedSession],
        lock: threading.Lock,
    ) -> None:
        self.session_id = session_id
        self._handler = handler
        self._lock = lock
        self._running = False
        self.start_count = 0
        self.stop_count = 0
        self.active_commands = 0
        self.max_active_commands = 0
        registry.append(self)

    @property
    def is_running(self) -> bool:
        return self._running

    def start(self) -> None:
        self._running = True
        self.start_count += 1

    def stop(self) -> None:
        self._running = False
        self.stop_count += 1

    def execute(
        self,
        args: Sequence[str],
        cancel_check: Callable[[], bool] | None = None,
    ) -> StayOpenResult:
        del cancel_check
        if not self._running:
            raise ExifToolError("Session non démarrée.")
        with self._lock:
            self.active_commands += 1
            self.max_active_commands = max(
                self.max_active_commands, self.active_commands
            )
        try:
            return self._handler(list(args), self)
        finally:
            with self._lock:
                self.active_commands -= 1


def _make_pool(
    handler: Callable[[list[str], _ScriptedSession], StayOpenResult],
    workers: int,
    **kwargs: Any,
) -> tuple[ExifToolReadPool, list[_ScriptedSession], Callable[[], int]]:
    lock = threading.Lock()
    sessions: list[_ScriptedSession] = []
    created = 0

    def factory() -> _ScriptedSession:
        nonlocal created
        with lock:
            created += 1
            sid = created
        return _ScriptedSession(sid, handler, sessions, lock)

    pool = ExifToolReadPool(factory, workers, **kwargs)
    return pool, sessions, lambda: created


def test_pool_lazy_start_and_no_concurrent_commands_per_session() -> None:
    lock = threading.Lock()
    concurrent_in_handler = 0
    peak_in_handler = 0

    def handler(args: list[str], _s: _ScriptedSession) -> StayOpenResult:
        nonlocal concurrent_in_handler, peak_in_handler
        with lock:
            concurrent_in_handler += 1
            peak_in_handler = max(peak_in_handler, concurrent_in_handler)
        time.sleep(0.03)
        with lock:
            concurrent_in_handler -= 1
        return StayOpenResult(output=args[-1], stderr="")

    pool, sessions, _ = _make_pool(handler, workers=3)
    with pool:
        assert sessions == []  # démarrage paresseux des processus
        futures = [pool.submit(lambda s, i=i: s.execute(["x", str(i)]).output) for i in range(12)]
        results = [f.result(timeout=5) for f in futures]

    assert results == [str(i) for i in range(12)]
    assert peak_in_handler >= 2  # parallélisme réel entre processus
    for session in sessions:
        assert session.max_active_commands == 1  # jamais 2 commandes à la fois
        assert session.is_running is False  # toutes fermées


def test_pool_restarts_session_after_timeout_and_keeps_other_workers_running() -> None:
    def handler(args: list[str], s: _ScriptedSession) -> StayOpenResult:
        if args[-1] == "poison":
            s._running = False  # comme StayOpenExifTool après un timeout
            raise ExifToolTimeoutError("timeout simulé")
        return StayOpenResult(output=f"ok:{args[-1]}", stderr="")

    with _make_pool(handler, workers=2)[0] as pool:
        f_bad = pool.submit(lambda s: s.execute(["poison"]))
        f_good = pool.submit(lambda s: s.execute(["good-1"]).output)
        with pytest.raises(ExifToolTimeoutError):
            f_bad.result(timeout=5)
        assert f_good.result(timeout=5) == "ok:good-1"

        # La session du worker ayant subi le timeout est recréée avant la tâche suivante.
        f_after = pool.submit(lambda s: s.execute(["after"]).output)
        assert f_after.result(timeout=5) == "ok:after"


def test_pool_recycles_sessions_between_tasks() -> None:
    calls = 0

    def handler(args: list[str], _s: _ScriptedSession) -> StayOpenResult:
        nonlocal calls
        calls += 1
        assert _s.active_commands == 1
        return StayOpenResult(output=args[-1], stderr="")

    pool, sessions, created_getter = _make_pool(
        handler, workers=1, recycle_after_tasks=3
    )
    with pool:
        for i in range(10):
            out = pool.submit(lambda s, i=i: s.execute([str(i)]).output).result(timeout=5)
            assert out == str(i)

    assert calls == 10
    assert created_getter() >= 3  # sessions remplacées au-delà du seuil de recyclage
    assert len(sessions) == created_getter()


def test_pool_close_uses_shared_join_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from readers import exiftool_pool

    monkeypatch.setattr(exiftool_pool, "_JOIN_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(exiftool_pool, "_FORCE_STOP_JOIN_TIMEOUT_SECONDS", 2.0)
    lock = threading.Lock()
    release = threading.Event()
    all_started = threading.Event()
    started = 0

    class _BlockingSession:
        is_running = True

        def start(self) -> None:
            pass

        def stop(self) -> None:
            self.is_running = False
            release.set()

        def execute(self, args, cancel_check=None) -> StayOpenResult:
            nonlocal started
            del args, cancel_check
            with lock:
                started += 1
                if started == 4:
                    all_started.set()
            release.wait(timeout=5.0)
            return StayOpenResult(output="ok", stderr="")

    pool = ExifToolReadPool(lambda: _BlockingSession(), 4)
    futures = [pool.submit(lambda s: s.execute(["x"])) for _ in range(4)]
    assert all_started.wait(timeout=2.0)
    t0 = time.monotonic()
    pool.close()
    elapsed = time.monotonic() - t0
    assert elapsed < 0.55
    assert all(f.done() for f in futures)


def test_pool_close_is_idempotent_and_rejects_new_submissions() -> None:
    pool, sessions, _ = _make_pool(
        lambda a, _s: StayOpenResult(output=a[-1], stderr=""), workers=2
    )
    pool.start()
    assert pool.submit(lambda s: s.execute(["ok"]).output).result(timeout=5) == "ok"
    pool.close()
    pool.close()  # idempotent
    for s in sessions:
        assert not s.is_running
    with pytest.raises(RuntimeError):
        pool.submit(lambda s: s.execute(["after-close"]))


def test_pool_rejects_invalid_workers() -> None:
    with pytest.raises(ValueError):
        ExifToolReadPool(lambda: None, 0)
    with pytest.raises(ValueError):
        ExifToolReadPool(lambda: None, True)  # type: ignore[arg-type]


def test_pool_lazy_submit_and_warm_up_without_prior_start_do_not_deadlock() -> None:
    """Régression : submit()/warm_up() appelés avant start()/with ne doivent pas bloquer."""
    handler_calls = 0

    def handler(args: list[str], _s: _ScriptedSession) -> StayOpenResult:
        nonlocal handler_calls
        handler_calls += 1
        return StayOpenResult(output=args[-1], stderr="")

    pool, sessions, _ = _make_pool(handler, workers=3)
    done = threading.Event()
    outcome: dict[str, Any] = {}

    def run_in_thread() -> None:
        try:
            # 1. warm_up() direct sans start() préalable
            warm_futs = pool.warm_up()
            assert all(f.result(timeout=5) for f in warm_futs)
            # 2. submit() direct sur un pool neuf (deuxième instance)
            pool2, _s2, _ = _make_pool(handler, workers=2)
            f2 = pool2.submit(lambda s: "direct")
            outcome["direct"] = f2.result(timeout=5)
            pool2.close()
            outcome["ok"] = True
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = repr(exc)
        finally:
            pool.close()
            done.set()

    worker = threading.Thread(target=run_in_thread, daemon=True)
    worker.start()
    worker.join(timeout=15.0)
    assert done.is_set(), "Blocage détecté (deadlock) lors de warm_up/submit sans start() préalable"
    assert outcome.get("ok") is True, outcome
    assert outcome["direct"] == "direct"
    assert len(sessions) == 3  # 3 sessions pré-chauffées créées
    assert all(s.is_running is False for s in sessions)
    assert handler_calls == 0  # warm_up n'a lancé aucune commande ExifTool


@pytest.mark.skipif(find_exiftool() is None, reason="ExifTool embarqué absent")
def test_real_exiftool_stay_open_pool_reads_exif_and_recycles(
    tmp_path: Path,
) -> None:
    import json

    from PIL import Image

    paths: list[Path] = []
    for i in range(8):
        p = tmp_path / f"photo_{i}.jpg"
        exif = Image.Exif()
        exif[0x010F] = f"Make-{i}"
        exif[0x0110] = "ModelePool"
        Image.new("RGB", (32, 24), (10 * i, 20, 30)).save(p, exif=exif)
        paths.append(p)

    from readers.exiftool_client import ExifToolClient

    client = ExifToolClient.from_config({})
    seen_makes: list[str] = []

    def task(session: Any, p: Path) -> str:
        result = session.execute(["-charset", "filename=utf8", "-json", "-n", str(p)])
        payload = json.loads(result.output)
        return str(payload[0]["Make"])

    with ExifToolReadPool.from_client(
        client, 3, timeout_seconds=30.0, recycle_after_tasks=2
    ) as pool:
        for round_index in range(3):
            futures = [pool.submit(lambda s, p=p: task(s, p)) for p in paths]
            values = [f.result(timeout=30) for f in futures]
            assert values == [f"Make-{i}" for i in range(8)]
            seen_makes.extend(values)
            del round_index

    assert len(seen_makes) == 24
