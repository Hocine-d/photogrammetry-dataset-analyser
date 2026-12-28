"""Tests unitaires de WorkerCoordinator et connect_finished (sans MainWindow)."""

from __future__ import annotations

import threading
from typing import cast

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QThread, Signal, Slot
from PySide6.QtWidgets import QApplication

import gui.worker_runner as worker_runner_module
from gui.worker_runner import WorkerCoordinator, WorkerTask
from gui.workers import connect_finished


@pytest.fixture(autouse=True)
def _flush_qt_deferred_deletes():
    """Draine les suppressions différées après la destruction des QThread."""
    yield
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app = QApplication.instance()
    if app is not None:
        app.processEvents()


class _CancellableFakeWorker(QObject):
    progress = Signal(int, int)
    error = Signal(str)
    cancelled = Signal()
    finished = Signal(object)

    def __init__(self, *, emit_cancelled_and_finished: bool = False) -> None:
        super().__init__()
        self.cancel_calls = 0
        self._emit_both = emit_cancelled_and_finished

    @Slot()
    def cancel(self) -> None:
        self.cancel_calls += 1

    @Slot()
    def run(self) -> None:
        self.progress.emit(1, 1)
        if self._emit_both:
            self.cancelled.emit()
        self.finished.emit("ok")


class _NonCancellableFakeWorker(QObject):
    error = Signal(str)
    metashape_finished = Signal(bool, str)

    @Slot()
    def run(self) -> None:
        self.metashape_finished.emit(True, "done")


class _PrepFakeWorker(QObject):
    error = Signal(str)
    preparation_finished = Signal(object)

    @Slot()
    def run(self) -> None:
        self.preparation_finished.emit("prep-ok")


class _ExifFakeWorker(QObject):
    error = Signal(str)
    exif_edit_finished = Signal(object)

    @Slot()
    def run(self) -> None:
        self.exif_edit_finished.emit("exif-ok")


class _BothSignalsWorker(QObject):
    finished = Signal(object)
    preparation_finished = Signal(object)


class _FinishedReceiver(QObject):
    """Reçoit ``finished`` dans le thread principal, comme les panneaux réels."""

    def __init__(self, coord: WorkerCoordinator, results: list[object]) -> None:
        super().__init__()
        self._coord = coord
        self._results = results

    @Slot(object)
    def on_finished(self, payload: object) -> None:
        self._coord.finish(WorkerTask.ANALYSIS)
        self._coord.finish(WorkerTask.ANALYSIS)  # idempotent
        self._results.append(payload)


class TestConnectFinished:
    @pytest.mark.parametrize(
        ("worker_cls", "expected_payload"),
        [
            (_CancellableFakeWorker, "ok"),
            (_PrepFakeWorker, "prep-ok"),
            (_NonCancellableFakeWorker, True),
            (_ExifFakeWorker, "exif-ok"),
        ],
    )
    def test_connects_matching_terminal_signal(
        self, worker_cls, expected_payload
    ) -> None:
        worker = worker_cls()
        received: list[object] = []
        assert connect_finished(worker, lambda *args: received.append(args[0])) is True
        worker.run()
        assert received == [expected_payload]

    def test_connects_first_signal_in_priority_order(self) -> None:
        worker = _BothSignalsWorker()
        received: list[object] = []
        assert connect_finished(worker, received.append) is True
        worker.preparation_finished.emit("second")
        worker.finished.emit("first")
        assert received == ["first"]

    def test_returns_false_when_no_finished_signal_exists(self) -> None:
        assert connect_finished(QObject(), lambda *_: None) is False


class TestWorkerCoordinator:
    def test_initial_state(self) -> None:
        coord = WorkerCoordinator()
        assert coord.active_task is WorkerTask.IDLE
        assert coord.exif_operation is None
        assert coord.fatal_error is None
        assert coord.cancel_requested is False
        assert coord.closing is False
        assert coord.is_thread_running() is False
        assert coord.is_busy is False
        assert coord.can_cancel is False
        assert coord.cleanup() is True

    def test_is_busy_and_can_cancel_follow_active_task_and_running_worker(self) -> None:
        class _RunningThread:
            def isRunning(self) -> bool:
                return True

        coord = WorkerCoordinator()
        assert coord.is_busy is False
        assert coord.can_cancel is False

        # Tâche déclarée sans thread : occupé mais pas annulable.
        coord._active_task = WorkerTask.ANALYSIS
        assert coord.is_busy is True
        assert coord.can_cancel is False

        coord._thread = cast(QThread, _RunningThread())
        coord._worker = _NonCancellableFakeWorker()
        assert coord.is_busy is True
        assert coord.can_cancel is False

        coord._worker = _CancellableFakeWorker()
        assert coord.can_cancel is True

        # Retour à IDLE avant l'arrêt effectif du thread : toujours occupé.
        coord._active_task = WorkerTask.IDLE
        assert coord.is_busy is True
        assert coord.can_cancel is True

        coord._thread = None
        coord._worker = None
        assert coord.is_busy is False
        assert coord.can_cancel is False

    def test_start_announces_busy_after_cleanup_and_running_thread(self, qtbot) -> None:
        coord = WorkerCoordinator()
        events: list[object] = []
        observations: dict[str, object] = {}
        original_cleanup = coord.cleanup

        def tracked_cleanup() -> bool:
            events.append("cleanup")
            return original_cleanup()

        coord.cleanup = tracked_cleanup  # type: ignore[method-assign]

        release = threading.Event()

        class _BlockingCancellableWorker(QObject):
            error = Signal(str)
            cancelled = Signal()
            finished = Signal(object)

            @Slot()
            def cancel(self) -> None:
                release.set()

            @Slot()
            def run(self) -> None:
                release.wait(3.0)
                self.finished.emit("ok")

        worker = _BlockingCancellableWorker()
        worker.finished.connect(worker.deleteLater)

        def on_busy(task: WorkerTask) -> None:
            events.append(task)
            if task is WorkerTask.ANALYSIS:
                observations["can_cancel"] = coord.can_cancel
                observations["is_busy"] = coord.is_busy
                observations["thread_running"] = coord.is_thread_running()

        coord.busy_changed.connect(on_busy)
        try:
            assert coord.start(WorkerTask.ANALYSIS, worker, lambda *_: None) is True
            assert events == ["cleanup", WorkerTask.ANALYSIS]
            assert observations == {
                "can_cancel": True,
                "is_busy": True,
                "thread_running": True,
            }
        finally:
            release.set()
            qtbot.waitUntil(lambda: not coord.is_thread_running(), timeout=3000)
            assert coord.cleanup() is True

    def test_start_emits_busy_changed_and_finish_is_idempotent(
        self, qtbot
    ) -> None:
        coord = WorkerCoordinator()
        tasks: list[WorkerTask] = []
        results: list[object] = []
        coord.busy_changed.connect(tasks.append)

        receiver = _FinishedReceiver(coord, results)
        worker = _CancellableFakeWorker()
        # Supprime le worker dans son propre thread avant l'arrêt de la boucle
        # d'événements ; sinon sa destruction Python au teardown peut déstabiliser Qt.
        worker.finished.connect(worker.deleteLater)
        assert coord.start(WorkerTask.ANALYSIS, worker, receiver.on_finished) is True
        assert coord.active_task is WorkerTask.ANALYSIS

        # Attendre la fin du QThread avant de laisser pytest-qt traiter les
        # événements : le polling pendant l'arrêt du thread provoquait un abort Qt.
        thread = coord._thread
        assert thread is not None
        assert thread.wait(3000)
        qtbot.waitUntil(lambda: results == ["ok"], timeout=3000)
        qtbot.waitUntil(lambda: not coord.is_thread_running(), timeout=3000)
        assert tasks == [WorkerTask.ANALYSIS, WorkerTask.IDLE]
        assert coord.active_task is WorkerTask.IDLE
        assert coord.cleanup() is True

    def test_thread_finished_signal_after_idle_and_thread_exit(self, qtbot) -> None:
        coord = WorkerCoordinator()
        events: list[str] = []
        coord.busy_changed.connect(lambda task: events.append(f"busy:{task.name}"))
        coord.thread_finished.connect(lambda: events.append("thread_finished"))
        results: list[object] = []
        receiver = _FinishedReceiver(coord, results)
        worker = _CancellableFakeWorker()
        worker.finished.connect(worker.deleteLater)
        assert coord.start(WorkerTask.ANALYSIS, worker, receiver.on_finished) is True
        thread = coord._thread
        assert thread is not None
        assert thread.wait(3000)
        qtbot.waitUntil(lambda: events.count("thread_finished") == 1, timeout=3000)
        assert "busy:IDLE" in events
        assert coord.is_busy is False
        assert coord.cleanup() is True

    def test_double_terminal_signal_cancelled_then_finished(self, qtbot) -> None:
        coord = WorkerCoordinator()
        events: list[str] = []
        worker = _CancellableFakeWorker(emit_cancelled_and_finished=True)

        def on_cancelled() -> None:
            coord.finish(WorkerTask.PREPARATION)
            events.append("cancelled")

        def on_finished(payload: object) -> None:
            coord.finish(WorkerTask.PREPARATION)
            events.append(f"finished:{payload}")

        assert (
            coord.start(
                WorkerTask.PREPARATION,
                worker,
                on_finished,
                slots={"cancelled": on_cancelled},
            )
            is True
        )
        qtbot.waitUntil(lambda: events == ["cancelled", "finished:ok"], timeout=3000)
        qtbot.waitUntil(lambda: not coord.is_thread_running(), timeout=3000)
        assert coord.active_task is WorkerTask.IDLE

    def test_finish_ignores_mismatched_task_and_clears_exif_op(self) -> None:
        coord = WorkerCoordinator()
        tasks: list[WorkerTask] = []
        coord.busy_changed.connect(tasks.append)
        coord._active_task = WorkerTask.EXIF
        coord._exif_operation = "strip_gps"

        coord.finish(WorkerTask.PREPARATION)
        assert coord.active_task is WorkerTask.EXIF
        assert coord.exif_operation == "strip_gps"
        assert tasks == []

        coord.finish(WorkerTask.EXIF)
        assert coord.active_task is WorkerTask.IDLE
        assert coord.exif_operation is None
        assert tasks == [WorkerTask.IDLE]

    def test_start_refused_when_previous_thread_does_not_stop_restores_state(
        self, monkeypatch
    ) -> None:
        coord = WorkerCoordinator()
        tasks: list[WorkerTask] = []
        coord.busy_changed.connect(tasks.append)
        coord._active_task = WorkerTask.EXIF
        coord._exif_operation = "export_gps"
        monkeypatch.setattr(coord, "cleanup", lambda: False)

        started = coord.start(
            WorkerTask.PREPARATION,
            _PrepFakeWorker(),
            lambda *_: None,
        )

        assert started is False
        assert coord.active_task is WorkerTask.EXIF
        assert coord.exif_operation == "export_gps"
        # cleanup() est tenté avant toute annonce : aucun aller-retour fugace.
        assert tasks == []

    def test_start_initialization_failure_rolls_back_and_emits_start_failed(
        self, monkeypatch
    ) -> None:
        coord = WorkerCoordinator()
        tasks: list[WorkerTask] = []
        failures: list[str] = []
        coord.busy_changed.connect(tasks.append)
        coord.start_failed.connect(failures.append)

        def fail_run(_worker, _thread) -> None:
            raise RuntimeError("boom")

        monkeypatch.setattr(worker_runner_module, "run_in_thread", fail_run)
        started = coord.start(
            WorkerTask.EXIF,
            _ExifFakeWorker(),
            lambda *_: None,
            exif_operation="strip_all",
        )

        assert started is False
        assert coord.active_task is WorkerTask.IDLE
        assert coord.exif_operation is None
        assert coord.is_thread_running() is False
        assert coord.is_busy is False
        assert tasks == []
        assert len(failures) == 1
        assert "boom" in failures[0]

    def test_cancel_ignores_non_cancellable_and_acts_on_cancellable(self) -> None:
        class _RunningThread:
            def isRunning(self) -> bool:
                return True

        coord = WorkerCoordinator()
        announced: list[bool] = []
        coord.cancel_announced.connect(lambda: announced.append(True))

        coord._thread = cast(QThread, _RunningThread())
        coord._worker = _NonCancellableFakeWorker()
        coord.cancel()
        assert coord.cancel_requested is False
        assert announced == []

        cancellable = _CancellableFakeWorker()
        coord._worker = cancellable
        coord.cancel()
        assert coord.cancel_requested is True
        assert cancellable.cancel_calls == 1
        assert announced == [True]

        coord._thread = None
        coord._worker = None

    def test_cleanup_timeout_preserves_non_cancellable_worker(self) -> None:
        class _StuckThread:
            def __init__(self) -> None:
                self.quit_calls = 0
                self.wait_calls: list[int] = []
                self.delete_later_calls = 0

            def isRunning(self) -> bool:
                return True

            def quit(self) -> None:
                self.quit_calls += 1

            def wait(self, timeout: int) -> bool:
                self.wait_calls.append(timeout)
                return False

            def deleteLater(self) -> None:
                self.delete_later_calls += 1

        stuck_thread = _StuckThread()
        worker = _NonCancellableFakeWorker()
        coord = WorkerCoordinator()
        coord._active_task = WorkerTask.METASHAPE
        coord._thread = cast(QThread, stuck_thread)
        coord._worker = worker

        assert coord.cleanup() is False
        assert coord._thread is stuck_thread
        assert coord._worker is worker
        assert coord.active_task is WorkerTask.METASHAPE
        assert coord.is_thread_running()
        assert not coord.cancel_requested
        assert stuck_thread.quit_calls == 1
        assert stuck_thread.wait_calls == [5000]
        assert stuck_thread.delete_later_calls == 0

    @pytest.mark.parametrize(
        "prefix",
        [
            "L'analyse a échoué",
            "La préparation a échoué",
            "L'opération EXIF a échoué",
        ],
    )
    def test_fatal_error_prefixes_vs_non_fatal_warning(
        self, caplog: pytest.LogCaptureFixture, prefix: str
    ) -> None:
        coord = WorkerCoordinator()
        reported: list[tuple[str, bool]] = []
        coord.error_reported.connect(lambda msg, fatal: reported.append((msg, fatal)))

        with caplog.at_level("DEBUG", logger="gui.worker_runner"):
            coord._on_worker_error(f"{prefix} : disque")
            coord._on_worker_error("photo.jpg : EXIF invalide")

        assert coord.fatal_error == f"{prefix} : disque"
        assert reported == [
            (f"{prefix} : disque", True),
            ("photo.jpg : EXIF invalide", False),
        ]
        assert caplog.records[0].levelname == "ERROR"
        assert caplog.records[1].levelname == "WARNING"

    def test_closing_transitions(self) -> None:
        coord = WorkerCoordinator()
        coord.begin_closing()
        assert coord.closing is True
        coord.abort_closing()
        assert coord.closing is False