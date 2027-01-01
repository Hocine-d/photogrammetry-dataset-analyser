"""Tests des Workers Qt (``gui/workers.py``)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any, cast

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QThread, Signal, Slot
from PySide6.QtWidgets import QApplication

from core.models import DatasetReport, PhotoStatus, PreparationSummary
from gui import workers as workers_module
from gui.workers import (
    FINISHED_SIGNAL_NAMES,
    AnalysisWorker,
    ExifEditWorker,
    MetashapeWorker,
    PreparationPrecheckWorker,
    PreparationWorker,
    _Cancellable,
    _format_exception,
    _freeze_config,
    _require_path,
    _tracked_cancel_check,
    _WorkerBase,
    connect_finished,
    run_in_thread,
)
from services.dataset_preparer import DatasetPreparer
from services.file_operations import ArchivePartialError
from tests.factories import (
    make_decision_snapshot,
    make_exif_edit_summary,
    make_metashape_result,
    make_operation,
    make_preparation_plan,
    make_preparation_summary,
    make_report,
)


class FakePreparer:
    """Double léger (``_is_real_preparer() == False``) pour les flux nominaux."""

    def __init__(self, *, invoke_cancel_check: bool = False) -> None:
        self.calls: list[tuple] = []
        self.invoke_cancel_check = invoke_cancel_check

    def resume(self, cancel_check=None, callbacks=None):
        self.calls.append(("resume", cancel_check))
        if self.invoke_cancel_check and cancel_check is not None:
            cancel_check()
        if callbacks and callbacks.on_progress:
            callbacks.on_progress(1, 2, "reprise")
        return make_preparation_summary(is_resume=True, operations=(make_operation(),))

    def archive_artifacts(self):
        self.calls.append(("archive",))
        return ("_Rejected_ancien",)

    def build_plan(self, name, decisions, keep_names=False, start_index=1):
        self.calls.append(("build_plan", name, decisions, keep_names, start_index))
        return f"plan:{name}"

    def execute(self, plan, cancel_check=None, callbacks=None, archived_dirs=()):
        self.calls.append(("execute", plan, archived_dirs))
        if self.invoke_cancel_check and cancel_check is not None:
            cancel_check()
        if callbacks and callbacks.on_file_processed:
            callbacks.on_file_processed("a.jpg", "renamed", "")
        if callbacks and callbacks.on_error:
            callbacks.on_error("avertissement fichier")
        return make_preparation_summary(renamed_count=1)


def _fake_preparer(preparer: Any) -> DatasetPreparer:
    """Adapte un double au paramètre concret sans changer l'API du worker."""
    return cast(DatasetPreparer, preparer)


class _RealPreparerDouble(DatasetPreparer):
    """Sous-classe de ``DatasetPreparer`` sans I/O reconnue par ``_is_real_preparer``."""

    def __init__(self, source: Path) -> None:
        self._source = source
        self._prep_dir = source / "_prep"
        self.calls: list[str] = []
        self.lock_events: list[str] = []
        self.next_plan = make_preparation_plan(source_path=source)
        self.next_archived: tuple[str, ...] = ()
        self.next_summary = make_preparation_summary(source_path=source)
        self.build_hook: Callable[[], Any] | None = None
        self.archive_hook: Callable[[], tuple[str, ...]] | None = None
        self.execute_hook: Callable[[Any], Any] | None = None
        self.resume_hook: Callable[[Any], Any] | None = None

    @contextmanager
    def operation_lock(self):
        self.lock_events.append("enter")
        try:
            yield
        finally:
            self.lock_events.append("exit")

    def build_plan(
        self,
        dataset_name: str,
        decisions,
        *,
        keep_names: bool = False,
        start_index: int = 1,
    ):
        del dataset_name, decisions, keep_names, start_index
        self.calls.append("build_plan")
        return self.build_hook() if self.build_hook is not None else self.next_plan

    def archive_artifacts(self):
        self.calls.append("archive_artifacts")
        return self.archive_hook() if self.archive_hook is not None else self.next_archived

    def execute(self, plan, cancel_check=None, callbacks=None, archived_dirs=()):
        del plan, callbacks, archived_dirs
        self.calls.append("execute")
        if self.execute_hook is not None:
            return self.execute_hook(cancel_check)
        return self.next_summary

    def resume(self, cancel_check=None, callbacks=None):
        del callbacks
        self.calls.append("resume")
        if self.resume_hook is not None:
            return self.resume_hook(cancel_check)
        return self.next_summary


def _run_thread_safely(qtbot, thread: QThread, *, timeout_ms: int = 3000) -> None:
    """Démarre ``thread`` et garantit sa terminaison propre même en cas d'échec."""
    try:
        with qtbot.waitSignal(thread.finished, timeout=timeout_ms):
            thread.start()
        assert thread.wait(2000)
    finally:
        if thread.isRunning():
            thread.quit()
            thread.wait(2000)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


# ---------------------------------------------------------------------------
# Helpers & contrat de branchement terminal
# ---------------------------------------------------------------------------


class TestHelpersAndConnectFinished:
    def test_format_exception_and_require_path(self) -> None:
        assert _format_exception(ValueError("détail")) == "détail"
        assert _format_exception(RuntimeError("")) == "RuntimeError"

        assert _require_path("dossier/sub", "source") == Path("dossier/sub")
        assert _require_path(Path("dossier"), "source") == Path("dossier")
        for bad in (None, "", "   "):
            with pytest.raises(ValueError, match="'source'"):
                _require_path(bad, "source")  # type: ignore[arg-type]

    def test_freeze_config_freezes_nested_mappings_and_preserves_proxy(self) -> None:
        raw: dict[str, Any] = {"analysis": {"max_workers": 2}, "ext": [".jpg"]}
        frozen = _freeze_config(raw)
        assert isinstance(frozen, MappingProxyType)
        assert isinstance(frozen["analysis"], MappingProxyType)
        assert frozen["ext"] == (".jpg",)
        raw["analysis"]["max_workers"] = 99
        assert frozen["analysis"]["max_workers"] == 2

        assert _freeze_config(frozen) is frozen
        sentinel = object()
        assert _freeze_config(sentinel) is sentinel  # type: ignore[arg-type]

    def test_tracked_cancel_check_observed_vs_late_vs_uninvoked(self) -> None:
        cancelled = False

        # Consulté à False puis annulation tardive -> reste False.
        check, was_cancelled, was_invoked = _tracked_cancel_check(lambda: cancelled)
        assert was_invoked() is False
        assert check() is False
        assert was_invoked() is True
        cancelled = True
        assert was_cancelled() is False

        # Consulté à True -> True.
        check2, was_cancelled2, was_invoked2 = _tracked_cancel_check(lambda: True)
        assert check2() is True
        assert was_invoked2() is True
        assert was_cancelled2() is True

        # Jamais consulté -> repli sur l'état courant.
        _, was_cancelled3, was_invoked3 = _tracked_cancel_check(lambda: cancelled)
        assert was_invoked3() is False
        assert was_cancelled3() is True

    def test_connect_finished_priority_and_fallbacks(self, tmp_path: Path) -> None:
        assert FINISHED_SIGNAL_NAMES == (
            "finished",
            "preparation_finished",
            "metashape_finished",
            "exif_edit_finished",
        )

        class MultiSignalWorker(QObject):
            finished = Signal(object)
            preparation_finished = Signal(object)

        calls: list[object] = []
        dummy = MultiSignalWorker()
        assert connect_finished(dummy, None) is False
        assert connect_finished(dummy, calls.append) is True
        dummy.preparation_finished.emit("ignored")
        dummy.finished.emit("ok")
        assert calls == ["ok"]

        assert connect_finished(_WorkerBase(), lambda: None) is False
        assert connect_finished(
            PreparationWorker(_fake_preparer(FakePreparer())), lambda _s: None
        ) is True
        assert connect_finished(
            MetashapeWorker("open", tmp_path, {}, tmp_path / "metashape.exe"),
            lambda _ok, _msg: None,
        ) is True
        assert connect_finished(
            ExifEditWorker("export_gps", tmp_path, {}, None), lambda _s: None
        ) is True


# ---------------------------------------------------------------------------
# Socle _WorkerBase / _Cancellable
# ---------------------------------------------------------------------------


class TestCancellable:
    def test_cancel_toggles_flag_and_double_run_is_rejected(self) -> None:
        base = _WorkerBase()
        base._begin_run()
        with pytest.raises(RuntimeError, match="une seule fois"):
            base._begin_run()

        worker = _Cancellable()
        assert worker._cancelled is False
        assert worker._is_cancelled() is False
        worker.cancel()
        assert worker._cancelled is True
        assert worker._is_cancelled() is True
        worker._cancelled = False
        assert worker._is_cancelled() is False

        events: list[tuple[str, str]] = []
        worker.error.connect(lambda msg: events.append(("error", msg)))
        worker.cancelled.connect(lambda: events.append(("cancelled", "")))
        worker._emit_failure("Phase KO", RuntimeError(""))
        assert events == [("error", "Phase KO : RuntimeError"), ("cancelled", "")]


# ---------------------------------------------------------------------------
# AnalysisWorker
# ---------------------------------------------------------------------------


class TestAnalysisWorker:
    def test_validates_source_freezes_config_and_forwards_callbacks(
        self, monkeypatch, default_cfg
    ) -> None:
        with pytest.raises(ValueError, match="'source'"):
            AnalysisWorker(default_cfg, "")  # type: ignore[arg-type]

        captured: dict[str, object] = {}

        class FakeEngine:
            def __init__(self, config, source, client=None) -> None:
                captured["config"] = config
                captured["source"] = source
                captured["client"] = client

            def run(self, callbacks=None, cancel_check=None):
                assert cancel_check() is False
                callbacks.on_progress(1, 3)
                callbacks.on_file("photo")
                callbacks.on_finding("finding")
                callbacks.on_stage("Lecture")
                callbacks.on_error("Avertissement")
                callbacks.on_cancelled()  # no-op
                return make_report()

        monkeypatch.setattr(workers_module, "AnalysisEngine", FakeEngine)
        mutable_cfg = {**default_cfg, "analysis": dict(default_cfg["analysis"])}
        client = object()
        worker = AnalysisWorker(mutable_cfg, Path("dataset"), client=client)

        events: list[tuple] = []
        worker.progress.connect(lambda done, total: events.append(("progress", done, total)))
        worker.file_processed.connect(lambda rec: events.append(("file", rec)))
        worker.finding_created.connect(lambda f: events.append(("finding", f)))
        worker.stage_changed.connect(lambda s: events.append(("stage", s)))
        worker.error.connect(lambda e: events.append(("error", e)))
        worker.cancelled.connect(lambda: events.append(("cancelled",)))
        worker.finished.connect(lambda r: events.append(("finished", r)))

        worker.run()

        assert isinstance(captured["config"], MappingProxyType)
        assert isinstance(captured["config"]["analysis"], MappingProxyType)
        assert captured["source"] == Path("dataset")
        assert captured["client"] is client
        assert events[:-1] == [
            ("progress", 1, 3),
            ("file", "photo"),
            ("finding", "finding"),
            ("stage", "Lecture"),
            ("error", "Avertissement"),
        ]
        assert events[-1][0] == "finished"

    def test_partial_report_emits_cancelled_before_finished(
        self, monkeypatch, default_cfg
    ) -> None:
        partial_report = make_report(is_partial=True)

        class FakeEngine:
            def __init__(self, *args, **kwargs) -> None:
                pass

            def run(self, callbacks=None, cancel_check=None):
                del callbacks
                assert cancel_check() is True
                return partial_report

        monkeypatch.setattr(workers_module, "AnalysisEngine", FakeEngine)
        worker = AnalysisWorker(default_cfg, Path("dataset"))
        worker.cancel()

        events: list[tuple] = []
        worker.cancelled.connect(lambda: events.append(("cancelled",)))
        worker.finished.connect(lambda r: events.append(("finished", r)))

        worker.run()
        assert events == [("cancelled",), ("finished", partial_report)]

    def test_exception_and_double_run_emit_error_then_cancelled(
        self, monkeypatch, default_cfg
    ) -> None:
        class FakeEngine:
            def __init__(self, *args, **kwargs) -> None:
                pass

            def run(self, callbacks=None, cancel_check=None):
                del callbacks, cancel_check
                raise RuntimeError("boum")

        monkeypatch.setattr(workers_module, "AnalysisEngine", FakeEngine)
        worker = AnalysisWorker(default_cfg, Path("dataset"))

        events: list[tuple[str, str]] = []
        worker.error.connect(lambda msg: events.append(("error", msg)))
        worker.cancelled.connect(lambda: events.append(("cancelled", "")))
        worker.finished.connect(lambda _r: events.append(("finished", "")))

        worker.run()
        assert events == [("error", "L'analyse a échoué : boum"), ("cancelled", "")]

        events.clear()
        worker.run()
        assert len(events) == 2
        assert events[0][0] == "error"
        assert events[0][1].startswith("L'analyse a échoué : ")
        assert "une seule fois" in events[0][1]
        assert events[1] == ("cancelled", "")


# ---------------------------------------------------------------------------
# PreparationWorker
# ---------------------------------------------------------------------------


class TestPreparationWorker:
    def test_requires_plan_or_decisions_only_for_real_preparer(self, tmp_path: Path) -> None:
        real_prep = _RealPreparerDouble(tmp_path)
        with pytest.raises(ValueError, match="requiert 'plan' ou 'decisions'"):
            PreparationWorker(real_prep, resume=False, plan=None, decisions=None)

        PreparationWorker(real_prep, resume=True, plan=None, decisions=None)
        PreparationWorker(_fake_preparer(FakePreparer()), resume=False, plan=None, decisions=None)

    def test_resume_ignores_archive_plan_and_decisions(self) -> None:
        preparer = FakePreparer()
        worker = PreparationWorker(
            _fake_preparer(preparer),
            plan="ignored",
            resume=True,
            archive=True,
            decisions=make_decision_snapshot(),
        )
        events: list[tuple] = []
        worker.preparation_progress.connect(
            lambda done, total, label: events.append(("progress", done, total, label))
        )
        worker.preparation_finished.connect(lambda s: events.append(("finished", s)))

        worker.run()

        assert len(preparer.calls) == 1
        assert preparer.calls[0][0] == "resume"
        assert events[0] == ("progress", 1, 2, "reprise")
        assert events[1][0] == "finished"
        assert events[1][1].is_resume is True

    def test_execute_with_plan_and_callbacks(self) -> None:
        preparer = FakePreparer()
        worker = PreparationWorker(_fake_preparer(preparer), plan="plan")
        events: list[tuple] = []
        worker.preparation_file_processed.connect(
            lambda path, result, err: events.append(("file", path, result, err))
        )
        worker.error.connect(lambda err: events.append(("error", err)))
        worker.preparation_finished.connect(lambda s: events.append(("finished", s)))

        worker.run()

        assert preparer.calls == [("execute", "plan", ())]
        assert events[:2] == [
            ("file", "a.jpg", "renamed", ""),
            ("error", "avertissement fichier"),
        ]
        assert events[2][0] == "finished"
        assert events[2][1].renamed_count == 1

    def test_archive_then_execute_and_build_plan_from_decisions(self) -> None:
        preparer = FakePreparer()
        worker = PreparationWorker(_fake_preparer(preparer), plan="plan", archive=True)
        worker.run()
        assert preparer.calls == [("archive",), ("execute", "plan", ("_Rejected_ancien",))]

        preparer2 = FakePreparer()
        snapshot = make_decision_snapshot({"a.jpg": PhotoStatus.KEPT})
        worker2 = PreparationWorker(
            _fake_preparer(preparer2),
            dataset_name="Site",
            decisions=snapshot,
            keep_names=True,
        )
        worker2.run()
        assert preparer2.calls == [
            ("build_plan", "Site", snapshot, True, 1),
            ("execute", "plan:Site", ()),
        ]

        preparer3 = FakePreparer()
        worker3 = PreparationWorker(
            _fake_preparer(preparer3),
            dataset_name="Site",
            decisions=snapshot,
            start_index=5,
        )
        worker3.run()
        assert preparer3.calls == [
            ("build_plan", "Site", snapshot, False, 5),
            ("execute", "plan:Site", ()),
        ]

    def test_real_preparer_lock_covers_archive_and_execute(self, tmp_path: Path) -> None:
        preparer = _RealPreparerDouble(tmp_path)
        worker = PreparationWorker(
            preparer,
            plan=make_preparation_plan(source_path=tmp_path),
            archive=True,
        )

        worker.run()

        assert preparer.calls == ["archive_artifacts", "execute"]
        assert preparer.lock_events == ["enter", "exit"]

    def test_cancellation_checkpoints_on_real_preparer(self, tmp_path: Path) -> None:
        # 1. Annulation avant run() -> aucun appel service, résumé vide annulé.
        p1 = _RealPreparerDouble(tmp_path)
        w1 = PreparationWorker(p1, plan=make_preparation_plan(source_path=tmp_path))
        w1.cancel()
        ev1: list[tuple] = []
        w1.cancelled.connect(lambda: ev1.append(("cancelled",)))
        w1.preparation_finished.connect(lambda s: ev1.append(("finished", s)))
        w1.run()
        assert p1.calls == []
        assert ev1[0] == ("cancelled",)
        assert isinstance(ev1[1][1], PreparationSummary)
        assert ev1[1][1].is_cancelled is True
        assert ev1[1][1].archived_dirs == ()

        # 2. Annulation dans build_plan() -> n'archive ni n'exécute.
        p2 = _RealPreparerDouble(tmp_path)
        w2 = PreparationWorker(
            p2, decisions=make_decision_snapshot(), archive=True, dataset_name="ds"
        )
        p2.build_hook = lambda: (w2.cancel(), make_preparation_plan(source_path=tmp_path))[1]
        ev2: list[tuple] = []
        w2.cancelled.connect(lambda: ev2.append(("cancelled",)))
        w2.preparation_finished.connect(lambda s: ev2.append(("finished", s)))
        w2.run()
        assert p2.calls == ["build_plan"]
        assert ev2[0] == ("cancelled",)
        assert ev2[1][1].is_cancelled is True

        # 3. Annulation dans archive_artifacts() -> n'exécute pas mais garde archived_dirs.
        p3 = _RealPreparerDouble(tmp_path)
        w3 = PreparationWorker(
            p3, plan=make_preparation_plan(source_path=tmp_path), archive=True
        )
        p3.archive_hook = lambda: (w3.cancel(), ("_prep_2026", "_Rejected_2026"))[1]
        ev3: list[tuple] = []
        w3.cancelled.connect(lambda: ev3.append(("cancelled",)))
        w3.preparation_finished.connect(lambda s: ev3.append(("finished", s)))
        w3.run()
        assert p3.calls == ["archive_artifacts"]
        assert ev3[0] == ("cancelled",)
        assert ev3[1][1].is_cancelled is True
        assert ev3[1][1].archived_dirs == ("_prep_2026", "_Rejected_2026")

        # 4. Annulation dans execute() -> cancel_check observé + summary.is_cancelled.
        p4 = _RealPreparerDouble(tmp_path)
        w4 = PreparationWorker(p4, plan=make_preparation_plan(source_path=tmp_path))

        def cancel_in_exec(cancel_check):
            assert cancel_check() is False
            w4.cancel()
            assert cancel_check() is True
            return make_preparation_summary(source_path=tmp_path, is_cancelled=True)

        p4.execute_hook = cancel_in_exec
        ev4: list[str] = []
        w4.cancelled.connect(lambda: ev4.append("cancelled"))
        w4.preparation_finished.connect(lambda _s: ev4.append("finished"))
        w4.run()
        assert ev4 == ["cancelled", "finished"]

    def test_late_cancel_and_fake_preparer_fallback(self, tmp_path: Path) -> None:
        # 1. Réel : cancel_check False puis annulation tardive -> pas de cancelled.
        prep_real = _RealPreparerDouble(tmp_path)
        w_real = PreparationWorker(prep_real, plan=make_preparation_plan(source_path=tmp_path))

        def late_exec(cancel_check):
            assert cancel_check() is False
            w_real.cancel()
            return make_preparation_summary(source_path=tmp_path, is_cancelled=False)

        prep_real.execute_hook = late_exec
        ev_real: list[str] = []
        w_real.cancelled.connect(lambda: ev_real.append("cancelled"))
        w_real.preparation_finished.connect(lambda _s: ev_real.append("finished"))
        w_real.run()
        assert ev_real == ["finished"]

        # 2. Fake avec cancel_check consulté False puis annulation tardive -> pas de cancelled.
        class LateCancelFake(FakePreparer):
            def execute(self, plan, cancel_check=None, callbacks=None, archived_dirs=()):
                res = super().execute(
                    plan,
                    cancel_check=cancel_check,
                    callbacks=callbacks,
                    archived_dirs=archived_dirs,
                )
                w_late.cancel()
                return res

        w_late = PreparationWorker(
            _fake_preparer(LateCancelFake(invoke_cancel_check=True)), plan="plan"
        )
        ev_late: list[str] = []
        w_late.cancelled.connect(lambda: ev_late.append("cancelled"))
        w_late.preparation_finished.connect(lambda _s: ev_late.append("finished"))
        w_late.run()
        assert ev_late == ["finished"]

        # 3. Fake sans invocation de cancel_check -> repli sur was_cancelled().
        class UninvokedFake:
            def execute(self, *_a, **_k):
                return SimpleNamespace(is_cancelled=False)

        w_uninvoked = PreparationWorker(_fake_preparer(UninvokedFake()), plan="plan")
        w_uninvoked.cancel()
        ev_uninvoked: list[str] = []
        w_uninvoked.cancelled.connect(lambda: ev_uninvoked.append("cancelled"))
        w_uninvoked.preparation_finished.connect(lambda _s: ev_uninvoked.append("finished"))
        w_uninvoked.run()
        assert ev_uninvoked == ["cancelled", "finished"]

    def test_archive_partial_error_emits_details_before_fatal_cancellation(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        details = {
            "planned": [("C:/data/_Rejected", "C:/data/_Rejected_old")],
            "done": [("C:/data/_Rejected", "C:/data/_Rejected_old")],
            "rollback_errors": ["C:/data/_Rejected_old → C:/data/_Rejected"],
        }

        class PartialPreparer(FakePreparer):
            def archive_artifacts(self):
                raise ArchivePartialError("archivage partiel", details)

        worker = PreparationWorker(
            _fake_preparer(PartialPreparer()), plan="plan", archive=True
        )
        events: list[tuple[str, object]] = []
        worker.archive_partial_details.connect(
            lambda payload: events.append(("details", payload))
        )
        worker.error.connect(lambda message: events.append(("error", message)))
        worker.cancelled.connect(lambda: events.append(("cancelled", "")))

        with caplog.at_level("ERROR", logger="gui.workers"):
            worker.run()

        assert events[0] == ("details", details)
        assert events[1][0] == "error"
        assert "archivage partiel" in str(events[1][1])
        assert events[2] == ("cancelled", "")
        assert "planned=" in caplog.text
        assert "rollback_errors=" in caplog.text

    def test_exception_missing_plan_and_double_run_emit_error_then_cancelled(
        self, tmp_path: Path
    ) -> None:
        class FailingPreparer(FakePreparer):
            def execute(self, *args, **kwargs):
                raise OSError("disque plein")

        events: list[tuple[str, str]] = []
        worker = PreparationWorker(_fake_preparer(FailingPreparer()), plan="plan")
        worker.error.connect(lambda e: events.append(("error", e)))
        worker.cancelled.connect(lambda: events.append(("cancelled", "")))
        worker.preparation_finished.connect(lambda _s: events.append(("finished", "")))

        worker.run()
        assert events == [("error", "La préparation a échoué : disque plein"), ("cancelled", "")]

        # Double run interdit -> même séquence.
        events.clear()
        worker.run()
        assert len(events) == 2
        assert events[0][0] == "error"
        assert "une seule fois" in events[0][1]
        assert events[1] == ("cancelled", "")

        # build_plan retournant None sur un vrai preparer -> erreur fatale.
        real_prep = _RealPreparerDouble(tmp_path)
        real_prep.build_hook = lambda: None
        w_no_plan = PreparationWorker(real_prep, decisions=make_decision_snapshot())
        ev_no_plan: list[tuple[str, str]] = []
        w_no_plan.error.connect(lambda e: ev_no_plan.append(("error", e)))
        w_no_plan.cancelled.connect(lambda: ev_no_plan.append(("cancelled", "")))
        w_no_plan.preparation_finished.connect(lambda _s: ev_no_plan.append(("finished", "")))
        w_no_plan.run()
        assert len(ev_no_plan) == 2
        assert ev_no_plan[0][1].startswith("La préparation a échoué : Aucun plan")
        assert ev_no_plan[1] == ("cancelled", "")


# ---------------------------------------------------------------------------
# MetashapeWorker
# ---------------------------------------------------------------------------


class TestPreparationPrecheckWorker:
    def test_run_emits_precheck_result(self) -> None:
        class Stub:
            def precheck(self) -> str:
                return "precheck-ok"

        worker = PreparationPrecheckWorker(cast(Any, Stub()))
        results: list[object] = []
        worker.finished.connect(results.append)
        worker.run()
        assert results == ["precheck-ok"]

    def test_error_emits_error_then_finished_none(self) -> None:
        class Stub:
            def precheck(self) -> object:
                raise OSError("boom")

        worker = PreparationPrecheckWorker(cast(Any, Stub()))
        events: list[tuple[str, object]] = []
        worker.error.connect(lambda message: events.append(("error", message)))
        worker.finished.connect(lambda result: events.append(("finished", result)))
        worker.run()
        assert events == [
            ("error", "Précontrôle impossible : boom"),
            ("finished", None),
        ]


class TestMetashapeWorker:
    def test_is_non_cancellable_and_validates_inputs(self, default_cfg) -> None:
        assert not hasattr(MetashapeWorker, "cancel")
        assert not hasattr(MetashapeWorker, "cancelled")

        exe = Path("metashape.exe")
        with pytest.raises(ValueError, match="Action Metashape"):
            MetashapeWorker("invalid", Path("dataset"), default_cfg, exe)
        with pytest.raises(ValueError, match="'source'"):
            MetashapeWorker("create", "", default_cfg, exe)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="'executable'"):
            MetashapeWorker("create", Path("dataset"), default_cfg, "")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="'psx_path'"):
            MetashapeWorker(
                "open", Path("dataset"), default_cfg, exe, psx_path="  "  # type: ignore[arg-type]
            )

    def test_create_action_freezes_config_and_emits_result_before_finished(
        self, monkeypatch, default_cfg
    ) -> None:
        calls: list[tuple] = []
        expected = make_metashape_result(
            success=True,
            has_warnings=True,
            imported_count=3,
            requested_count=4,
            message="Projet créé et ouvert",
            psx_path=Path("Trip.psx"),
        )

        def fake_create(source, config, executable, name, progress=None):
            calls.append((source, config, executable, name))
            assert isinstance(config, MappingProxyType)
            if progress:
                progress("Création…")
            return expected

        monkeypatch.setattr(workers_module.metashape_launcher, "create_and_open", fake_create)
        mutable_cfg = {**default_cfg, "metashape": dict(default_cfg["metashape"])}
        worker = MetashapeWorker(
            "create",
            Path("dataset"),
            mutable_cfg,
            Path("metashape.exe"),
            "Trip",
        )
        events: list[tuple] = []
        worker.metashape_progress.connect(lambda msg: events.append(("progress", msg)))
        worker.metashape_result.connect(lambda res: events.append(("result", res)))
        worker.metashape_finished.connect(lambda ok, msg: events.append(("finished", ok, msg)))

        worker.run()

        assert calls[0][0] == Path("dataset")
        assert calls[0][2] == Path("metashape.exe")
        assert calls[0][3] == "Trip"
        assert events == [
            ("progress", "Création…"),
            ("result", expected),
            ("finished", True, "Projet créé et ouvert"),
        ]

    def test_open_action_uses_find_project_or_explicit_psx(
        self, monkeypatch, default_cfg
    ) -> None:
        project = Path("dataset/Trip.psx")
        calls: list[tuple[Path, Path]] = []

        monkeypatch.setattr(
            workers_module.metashape_launcher,
            "find_project",
            lambda source, name: project,
        )
        def fake_open_existing(psx, executable):
            calls.append((psx, executable))
            return make_metashape_result(success=False, message="Déjà ouvert", psx_path=psx)

        monkeypatch.setattr(workers_module.metashape_launcher, "open_existing", fake_open_existing)
        worker = MetashapeWorker(
            "open",
            Path("dataset"),
            default_cfg,
            Path("metashape.exe"),
            "Trip",
        )
        events: list[tuple] = []
        worker.metashape_result.connect(lambda r: events.append(("result", r)))
        worker.metashape_finished.connect(lambda ok, msg: events.append(("finished", ok, msg)))
        worker.run()

        assert calls == [(project, Path("metashape.exe"))]
        assert events[0][0] == "result"
        assert events[1] == ("finished", False, "Déjà ouvert")

        # Chemin .psx explicite -> find_project jamais appelé.
        calls.clear()
        monkeypatch.setattr(
            workers_module.metashape_launcher,
            "find_project",
            lambda *_a, **_k: pytest.fail("find_project ne doit pas être appelé"),
        )
        w2 = MetashapeWorker(
            "open",
            Path("dataset"),
            default_cfg,
            Path("metashape.exe"),
            psx_path=Path("explicit.psx"),
        )
        w2.run()
        assert calls == [(Path("explicit.psx"), Path("metashape.exe"))]

    def test_exception_and_double_run_emit_only_metashape_finished_false(
        self, monkeypatch, default_cfg
    ) -> None:
        def failing(*args, **kwargs):
            raise OSError("exe introuvable")

        monkeypatch.setattr(workers_module.metashape_launcher, "create_and_open", failing)
        worker = MetashapeWorker(
            "create", Path("dataset"), default_cfg, Path("absent.exe"), "Trip"
        )
        events: list[tuple] = []
        worker.error.connect(lambda e: events.append(("error", e)))
        worker.metashape_result.connect(lambda r: events.append(("result", r)))
        worker.metashape_finished.connect(lambda ok, msg: events.append(("finished", ok, msg)))

        worker.run()
        assert events == [("finished", False, "Erreur Metashape : exe introuvable")]

        events.clear()
        worker.run()
        assert len(events) == 1
        assert events[0][0] == "finished"
        assert events[0][1] is False
        assert events[0][2].startswith("Erreur Metashape : ")
        assert "une seule fois" in events[0][2]


# ---------------------------------------------------------------------------
# ExifEditWorker
# ---------------------------------------------------------------------------


class TestExifEditWorker:
    def test_validates_inputs(self, default_cfg) -> None:
        with pytest.raises(ValueError, match="Opération EXIF"):
            ExifEditWorker("unknown_op", Path("dataset"), default_cfg, None)
        with pytest.raises(ValueError, match="'source'"):
            ExifEditWorker("export_gps", "", default_cfg, None)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        ("action", "function_name"),
        [
            ("export_gps", "export_gps"),
            ("strip_gps", "strip_gps"),
            ("strip_all", "strip_all"),
        ],
    )
    def test_operation_dispatch_freezes_config_and_forwards_callbacks(
        self, monkeypatch, default_cfg, action: str, function_name: str
    ) -> None:
        calls: list[tuple] = []

        def fake(source, config, client, cancel_check=None, callbacks=None):
            calls.append((source, config, client))
            assert isinstance(config, MappingProxyType)
            assert cancel_check() is False
            callbacks.on_progress(1, 1, "étape")
            callbacks.on_file_processed("a.jpg", "ok", "")
            callbacks.on_error("warn exif")
            return make_exif_edit_summary(operation=action, processed_count=1)

        monkeypatch.setattr(workers_module.exif_editor, function_name, fake)
        mutable_cfg = {**default_cfg, "exiftool": dict(default_cfg["exiftool"])}
        worker = ExifEditWorker(action, Path("dataset"), mutable_cfg, "client")

        events: list[tuple] = []
        worker.exif_edit_progress.connect(
            lambda done, total, label: events.append(("progress", done, total, label))
        )
        worker.exif_edit_file_processed.connect(
            lambda path, result, err: events.append(("file", path, result, err))
        )
        worker.error.connect(lambda err: events.append(("error", err)))
        worker.cancelled.connect(lambda: events.append(("cancelled",)))
        worker.exif_edit_finished.connect(lambda s: events.append(("finished", s)))

        worker.run()

        assert calls[0][0] == Path("dataset")
        assert calls[0][2] == "client"
        assert events[:-1] == [
            ("progress", 1, 1, "étape"),
            ("file", "a.jpg", "ok", ""),
            ("error", "warn exif"),
        ]
        assert events[-1][0] == "finished"
        assert events[-1][1].operation == action

    def test_cancellation_observed_uninvoked_and_late(
        self, monkeypatch, default_cfg
    ) -> None:
        summary = make_exif_edit_summary(operation="export_gps", processed_count=1)

        # 1. Observée -> cancelled avant exif_edit_finished.
        monkeypatch.setattr(
            workers_module.exif_editor,
            "export_gps",
            lambda _s, _c, _cl, *, cancel_check, callbacks: (
                cancel_check(),
                summary,
            )[1],
        )
        w1 = ExifEditWorker("export_gps", Path("dataset"), default_cfg, "client")
        w1.cancel()
        ev1: list[str] = []
        w1.cancelled.connect(lambda: ev1.append("cancelled"))
        w1.exif_edit_finished.connect(lambda _s: ev1.append("finished"))
        w1.run()
        assert ev1 == ["cancelled", "finished"]

        # 2. Jamais consultée + cancel() -> repli sur True -> cancelled avant finished.
        monkeypatch.setattr(
            workers_module.exif_editor,
            "export_gps",
            lambda *args, **kwargs: summary,
        )
        w2 = ExifEditWorker("export_gps", Path("dataset"), default_cfg, "client")
        w2.cancel()
        ev2: list[str] = []
        w2.cancelled.connect(lambda: ev2.append("cancelled"))
        w2.exif_edit_finished.connect(lambda _s: ev2.append("finished"))
        w2.run()
        assert ev2 == ["cancelled", "finished"]

        # 3. Annulation tardive après cancel_check() == False -> pas de cancelled.
        def op_late(_s, _c, _cl, *, cancel_check, callbacks):
            del callbacks
            assert cancel_check() is False
            w3.cancel()
            return summary

        monkeypatch.setattr(workers_module.exif_editor, "export_gps", op_late)
        w3 = ExifEditWorker("export_gps", Path("dataset"), default_cfg, "client")
        ev3: list[str] = []
        w3.cancelled.connect(lambda: ev3.append("cancelled"))
        w3.exif_edit_finished.connect(lambda _s: ev3.append("finished"))
        w3.run()
        assert ev3 == ["finished"]

    def test_exception_and_double_run_emit_error_then_cancelled(
        self, monkeypatch, default_cfg
    ) -> None:
        def failing(*args, **kwargs):
            raise RuntimeError("ExifTool absent")

        monkeypatch.setattr(workers_module.exif_editor, "strip_gps", failing)
        worker = ExifEditWorker("strip_gps", Path("dataset"), default_cfg, "client")
        events: list[tuple[str, str]] = []
        worker.error.connect(lambda e: events.append(("error", e)))
        worker.cancelled.connect(lambda: events.append(("cancelled", "")))
        worker.exif_edit_finished.connect(lambda _s: events.append(("finished", "")))

        worker.run()
        assert events == [("error", "L'opération EXIF a échoué : ExifTool absent"), ("cancelled", "")]

        events.clear()
        worker.run()
        assert len(events) == 2
        assert events[0][0] == "error"
        assert "une seule fois" in events[0][1]
        assert events[1] == ("cancelled", "")


# ---------------------------------------------------------------------------
# Exécution réelle en QThread (run_in_thread)
# ---------------------------------------------------------------------------


class TestRunInThread:
    def test_validates_parent_run_and_terminal_signals(self, qt_app) -> None:
        del qt_app
        thread = QThread()

        parent = QObject()
        with pytest.raises(ValueError, match="parent"):
            run_in_thread(_Cancellable(parent=parent), thread)

        class NoRunWorker(QObject):
            finished = Signal()

        with pytest.raises(TypeError, match="run"):
            run_in_thread(NoRunWorker(), thread)

        class NoTerminalWorker(QObject):
            error = Signal(str)

            def run(self) -> None:
                pass

        with pytest.raises(ValueError, match="signal terminal"):
            run_in_thread(NoTerminalWorker(), thread)

    def test_executes_real_analysis_worker_and_delivers_to_main_thread(
        self, qtbot, dataset_dir: Path, make_jpeg, fake_exiftool_client, default_cfg
    ) -> None:
        class MainReceiver(QObject):
            def __init__(self) -> None:
                super().__init__()
                self.reports: list[object] = []
                self.delivery_threads: list[QThread] = []

            @Slot(object)
            def on_finished(self, report: object) -> None:
                self.delivery_threads.append(QThread.currentThread())
                self.reports.append(report)

        make_jpeg("photo_01.jpg")
        main_thread = QThread.currentThread()
        receiver = MainReceiver()

        worker = AnalysisWorker(default_cfg, dataset_dir, client=fake_exiftool_client)
        thread = QThread()
        worker.finished.connect(receiver.on_finished)
        run_in_thread(worker, thread)

        assert worker.thread() is thread
        _run_thread_safely(qtbot, thread)

        assert len(receiver.reports) == 1
        report = receiver.reports[0]
        assert isinstance(report, DatasetReport)
        assert report.summary.images_supported == 1
        assert receiver.delivery_threads == [main_thread]
        assert not thread.isRunning()

    def test_keeps_thread_alive_on_error_only_and_supports_custom_signal(
        self, qtbot
    ) -> None:
        class ProbeWorker(QObject):
            error = Signal(str)
            custom_done = Signal()

            def __init__(self) -> None:
                super().__init__()
                self.release_event = threading.Event()
                self.worker_thread: QThread | None = None

            @Slot()
            def run(self) -> None:
                self.worker_thread = QThread.currentThread()
                self.error.emit("erreur non fatale")
                assert self.release_event.wait(timeout=5.0)
                self.custom_done.emit()

        main_thread = QThread.currentThread()
        worker = ProbeWorker()
        thread = QThread()
        run_in_thread(worker, thread, terminal_signals=("custom_done",))

        try:
            with qtbot.waitSignal(worker.error, timeout=3000) as blocker:
                thread.start()
            assert thread.isRunning() is True
            assert blocker.args == ["erreur non fatale"]

            with qtbot.waitSignal(thread.finished, timeout=3000):
                worker.release_event.set()
            assert thread.wait(2000)
        finally:
            worker.release_event.set()
            if thread.isRunning():
                thread.quit()
                thread.wait(2000)
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            QApplication.processEvents()

        assert worker.worker_thread is thread
        assert worker.worker_thread is not main_thread

    def test_cooperative_cancel_and_metashape_error_quit_thread(
        self, qtbot, monkeypatch, default_cfg, tmp_path: Path
    ) -> None:
        started_event = threading.Event()
        poll_event = threading.Event()

        def blocking_strip_gps(_src, _cfg, _client, *, cancel_check, callbacks):
            del callbacks
            started_event.set()
            while not cancel_check():
                poll_event.wait(0.01)
            return make_exif_edit_summary(operation="strip_gps")

        monkeypatch.setattr(workers_module.exif_editor, "strip_gps", blocking_strip_gps)
        exif_worker = ExifEditWorker("strip_gps", tmp_path, default_cfg, None)
        exif_thread = QThread()
        run_in_thread(exif_worker, exif_thread)

        events: list[str] = []
        exif_worker.cancelled.connect(lambda: events.append("cancelled"))
        exif_worker.exif_edit_finished.connect(lambda _s: events.append("finished"))

        try:
            exif_thread.start()
            assert started_event.wait(timeout=2.0)
            with qtbot.waitSignal(exif_thread.finished, timeout=3000):
                exif_worker.cancel()
                poll_event.set()
            assert exif_thread.wait(2000)
        finally:
            exif_worker.cancel()
            poll_event.set()
            if exif_thread.isRunning():
                exif_thread.quit()
                exif_thread.wait(2000)
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            QApplication.processEvents()

        assert events == ["cancelled", "finished"]

        monkeypatch.setattr(
            workers_module.metashape_launcher,
            "open_existing",
            lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("échec ouverture")),
        )
        ms_worker = MetashapeWorker(
            "open",
            tmp_path,
            default_cfg,
            tmp_path / "metashape.exe",
            psx_path=tmp_path / "p.psx",
        )
        ms_thread = QThread()
        run_in_thread(ms_worker, ms_thread)
        ms_results: list[tuple[bool, str]] = []
        ms_worker.metashape_finished.connect(lambda ok, msg: ms_results.append((ok, msg)))

        _run_thread_safely(qtbot, ms_thread)
        assert ms_results == [(False, "Erreur Metashape : échec ouverture")]