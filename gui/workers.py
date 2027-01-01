"""Workers d'exécution en arrière-plan.

Un Worker par phase, prévu pour une seule exécution puis détruit via
``deleteLater``. Les objets passés via ``Signal(object)`` ou ``decisions``
sont supposés immuables pour la sûreté inter-threads.
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from PySide6.QtCore import QObject, QThread, Signal, Slot

from core.analysis_engine import AnalysisCallbacks, AnalysisEngine
from core.immutable import deep_freeze
from core.models import DatasetReport, PreparationSummary
from services import exif_editor, metashape_launcher
from services.dataset_preparer import DatasetPreparer, PreparationCallbacks
from services.exif_editor import ExifEditCallbacks
from services.file_operations import ArchivePartialError

LOGGER = logging.getLogger(__name__)

FINISHED_SIGNAL_NAMES: tuple[str, ...] = (
    "finished",
    "preparation_finished",
    "metashape_finished",
    "exif_edit_finished",
)
_DEFAULT_TERMINAL_SIGNALS: tuple[str, ...] = (*FINISHED_SIGNAL_NAMES, "cancelled")
_EXIF_OPERATION_NAMES: frozenset[str] = frozenset(
    {"export_gps", "strip_gps", "strip_all"}
)
_METASHAPE_ACTIONS: frozenset[str] = frozenset({"create", "open"})


def _format_exception(exc: Exception) -> str:
    return str(exc) or type(exc).__name__


def _require_path(value: Path | str, field_name: str) -> Path:
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError(f"Le chemin {field_name!r} ne peut pas être vide.")
    return Path(value)


def _freeze_config(config: Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(config, MappingProxyType):
        return config
    if isinstance(config, Mapping):
        return deep_freeze(config)
    return config


def _tracked_cancel_check(
    is_cancelled: Callable[[], bool],
) -> tuple[Callable[[], bool], Callable[[], bool], Callable[[], bool]]:
    """Enveloppe ``cancel_check`` pour distinguer une annulation observée
    pendant l'exécution d'une annulation tardive survenue après la fin."""
    invoked = threading.Event()
    observed = threading.Event()

    def _check() -> bool:
        invoked.set()
        if is_cancelled():
            observed.set()
            return True
        return False

    def _was_cancelled() -> bool:
        if invoked.is_set():
            return observed.is_set()
        return is_cancelled()

    return _check, _was_cancelled, invoked.is_set


class _WorkerBase(QObject):
    """Socle commun des workers exécutés dans un QThread dédié."""

    error = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._run_lock = threading.Lock()
        self._started = False

    def _begin_run(self) -> None:
        with self._run_lock:
            if self._started:
                raise RuntimeError(
                    f"{type(self).__name__}.run() ne peut être exécuté qu'une seule fois."
                )
            self._started = True


class _Cancellable(_WorkerBase):
    """Base coopérative : l'annulation est un événement thread-safe consulté
    entre deux opérations, jamais un arrêt brutal d'un thread."""

    cancelled = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._cancel_event = threading.Event()

    @property
    def _cancelled(self) -> bool:
        return self._cancel_event.is_set()

    @_cancelled.setter
    def _cancelled(self, value: bool) -> None:
        if value:
            self._cancel_event.set()
        else:
            self._cancel_event.clear()

    @Slot()
    def cancel(self) -> None:
        self._cancel_event.set()

    def _is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def _emit_failure(self, prefix: str, exc: Exception) -> None:
        LOGGER.exception("%s", prefix)
        self.error.emit(f"{prefix} : {_format_exception(exc)}")
        self.cancelled.emit()


class AnalysisWorker(_Cancellable):

    progress = Signal(int, int)
    file_processed = Signal(object)   # PhotoRecord
    finding_created = Signal(object)  # Finding
    stage_changed = Signal(str)
    finished = Signal(object)         # DatasetReport

    def __init__(
        self,
        config: Mapping[str, Any],
        source: Path,
        client: Any = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        frozen_config = _freeze_config(config)
        source_path = _require_path(source, "source")
        self._engine = AnalysisEngine(frozen_config, source_path, client=client)

    @Slot()
    def run(self) -> None:
        callbacks = AnalysisCallbacks(
            on_progress=self.progress.emit,
            on_file=self.file_processed.emit,
            on_finding=self.finding_created.emit,
            on_error=self.error.emit,
            on_stage=self.stage_changed.emit,
            on_cancelled=lambda: None,  # géré via report.is_partial ci-dessous
        )
        try:
            self._begin_run()
            report = self._engine.run(callbacks=callbacks, cancel_check=self._is_cancelled)
        except Exception as exc:  # noqa: BLE001
            self._emit_failure("L'analyse a échoué", exc)
            return
        if isinstance(report, DatasetReport):
            try:
                from gui.report_precompute import compute_precompute

                compute_precompute(report)
            except Exception as exc:  # noqa: BLE001 — meilleur effort, repli UI
                LOGGER.warning("Pré-calcul du rapport ignoré (repli UI) : %s", exc)
        if report.is_partial:
            self.cancelled.emit()
        self.finished.emit(report)


class PreparationWorker(_Cancellable):
    """Exécute la phase de préparation (ou reprend via ``preparer.resume``).

    ``resume=True`` ignore ``archive``, ``plan`` et ``decisions``. Sinon, le
    plan n'est construit depuis ``decisions`` que si ``plan is None`` et
    ``decisions is not None``.
    """

    preparation_progress = Signal(int, int, str)
    preparation_file_processed = Signal(str, str, str)
    preparation_finished = Signal(object)  # PreparationSummary
    archive_partial_details = Signal(object)  # ArchivePartialError.details

    def __init__(
        self,
        preparer: DatasetPreparer,
        plan: Any = None,
        resume: bool = False,
        archive: bool = False,
        dataset_name: str = "",
        decisions: Any = None,
        keep_names: bool = False,
        start_index: int = 1,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        if (
            not resume
            and self._is_real_preparer(preparer)
            and plan is None
            and decisions is None
        ):
            raise ValueError(
                "PreparationWorker requiert 'plan' ou 'decisions' lorsque resume=False."
            )
        self._preparer = preparer
        self._plan = plan
        self._resume = resume
        self._archive = archive
        self._dataset_name = dataset_name
        self._decisions = decisions
        self._keep_names = keep_names
        self._start_index = start_index

    @staticmethod
    def _is_real_preparer(preparer: Any) -> bool:
        return (
            isinstance(preparer, DatasetPreparer)
            and isinstance(getattr(preparer, "_source", None), Path)
            and isinstance(getattr(preparer, "_prep_dir", None), Path)
        )

    def _empty_cancelled_summary(
        self, archived_dirs: tuple[str, ...] = ()
    ) -> PreparationSummary:
        return PreparationSummary(
            prepared_at=datetime.now().astimezone(),
            is_resume=self._resume,
            archived_dirs=archived_dirs,
            source_path=self._preparer._source,
            prep_dir=self._preparer._prep_dir,
            accepted_count=0,
            rejected_count=0,
            unreadable_count=0,
            renamed_count=0,
            moved_count=0,
            failed_count=0,
            skipped_count=0,
            operations=(),
            is_cancelled=True,
        )

    @Slot()
    def run(self) -> None:
        callbacks = PreparationCallbacks(
            on_progress=self.preparation_progress.emit,
            on_file_processed=self.preparation_file_processed.emit,
            on_error=self.error.emit,
        )
        cancel_check, was_cancelled, was_invoked = _tracked_cancel_check(
            self._is_cancelled
        )
        real_preparer = self._is_real_preparer(self._preparer)
        try:
            self._begin_run()
            if real_preparer and self._is_cancelled():
                self.cancelled.emit()
                self.preparation_finished.emit(self._empty_cancelled_summary())
                return

            with ExitStack() as stack:
                if real_preparer:
                    stack.enter_context(self._preparer.operation_lock())

                if self._resume:
                    summary = self._preparer.resume(
                        cancel_check=cancel_check, callbacks=callbacks
                    )
                else:
                    plan = self._plan
                    if plan is None and self._decisions is not None:
                        plan = self._preparer.build_plan(
                            self._dataset_name,
                            self._decisions,
                            keep_names=self._keep_names,
                            start_index=self._start_index,
                        )
                    if real_preparer and plan is None:
                        raise ValueError(
                            "Aucun plan de préparation disponible pour l'exécution."
                        )
                    if real_preparer and self._is_cancelled():
                        self.cancelled.emit()
                        self.preparation_finished.emit(self._empty_cancelled_summary())
                        return

                    archived_dirs: tuple[str, ...] = ()
                    if self._archive and not self._is_cancelled():
                        archived_dirs = self._preparer.archive_artifacts()
                    if real_preparer and self._is_cancelled():
                        self.cancelled.emit()
                        self.preparation_finished.emit(
                            self._empty_cancelled_summary(tuple(archived_dirs))
                        )
                        return

                    summary = self._preparer.execute(
                        plan,
                        cancel_check=cancel_check,
                        callbacks=callbacks,
                        archived_dirs=archived_dirs,
                    )
        except ArchivePartialError as exc:
            LOGGER.error(
                "Archivage partiel : planned=%r, done=%r, rollback_errors=%r",
                exc.details.get("planned"),
                exc.details.get("done"),
                exc.details.get("rollback_errors"),
            )
            self.archive_partial_details.emit(exc.details)
            self._emit_failure("La préparation a échoué", exc)
            return
        except Exception as exc:  # noqa: BLE001
            self._emit_failure("La préparation a échoué", exc)
            return

        if was_invoked() or isinstance(summary, PreparationSummary):
            emit_cancelled = bool(getattr(summary, "is_cancelled", False))
        else:
            emit_cancelled = bool(getattr(summary, "is_cancelled", False)) or was_cancelled()

        if emit_cancelled:
            self.cancelled.emit()
        self.preparation_finished.emit(summary)


class PreparationPrecheckWorker(_WorkerBase):
    """Exécute le précontrôle lourd de préparation hors du thread UI.

    Lit et valide ``preparation_plan.json`` / ``rename_mapping.csv`` via
    ``preparer.precheck()`` puis émet ``finished(result)``. En cas d'erreur,
    émet ``error`` puis ``finished(None)`` pour toujours relâcher le worker.
    """

    finished = Signal(object)  # PreparationPrecheck | None

    def __init__(
        self,
        preparer: DatasetPreparer,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._preparer = preparer

    @Slot()
    def run(self) -> None:
        try:
            self._begin_run()
            result = self._preparer.precheck()
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Le précontrôle de préparation a échoué")
            self.error.emit(f"Précontrôle impossible : {_format_exception(exc)}")
            self.finished.emit(None)
            return
        self.finished.emit(result)


class MetashapeWorker(_WorkerBase):
    """Crée ou ouvre un projet Metashape (bloquant, hors du thread principal).

    Non annulable : n'expose ni ``cancel`` ni ``cancelled`` et émet ses échecs
    via ``metashape_finished(False, ...)``.
    """

    metashape_progress = Signal(str)
    metashape_result = Signal(object)
    metashape_finished = Signal(bool, str)

    def __init__(
        self,
        action: str,
        source: Path,
        config: Mapping[str, Any],
        executable: Path,
        dataset_name: str = "",
        psx_path: Path | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        if action not in _METASHAPE_ACTIONS:
            raise ValueError(f"Action Metashape non supportée : {action!r}")
        self._action = action
        self._source = _require_path(source, "source")
        self._config = _freeze_config(config)
        self._executable = _require_path(executable, "executable")
        self._dataset_name = dataset_name
        self._psx_path = _require_path(psx_path, "psx_path") if psx_path is not None else None

    @Slot()
    def run(self) -> None:
        try:
            self._begin_run()
            if self._action == "create":
                result = metashape_launcher.create_and_open(
                    self._source,
                    self._config,
                    self._executable,
                    self._dataset_name,
                    progress=self.metashape_progress.emit,
                )
            else:
                psx = self._psx_path or metashape_launcher.find_project(
                    self._source, self._dataset_name
                )
                result = metashape_launcher.open_existing(psx, self._executable)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("La phase Metashape a échoué")
            self.metashape_finished.emit(False, f"Erreur Metashape : {_format_exception(exc)}")
            return
        self.metashape_result.emit(result)
        self.metashape_finished.emit(result.success, result.message)


class ExifEditWorker(_Cancellable):

    exif_edit_progress = Signal(int, int, str)
    exif_edit_file_processed = Signal(str, str, str)
    exif_edit_finished = Signal(object)  # ExifEditSummary

    def __init__(
        self,
        operation: str,
        source: Path,
        config: Mapping[str, Any],
        client: Any,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        if operation not in _EXIF_OPERATION_NAMES:
            raise ValueError(f"Opération EXIF non supportée : {operation!r}")
        self._operation = operation  # "export_gps" | "strip_gps" | "strip_all"
        self._source = _require_path(source, "source")
        self._config = _freeze_config(config)
        self._client = client

    @Slot()
    def run(self) -> None:
        callbacks = ExifEditCallbacks(
            on_progress=self.exif_edit_progress.emit,
            on_file_processed=self.exif_edit_file_processed.emit,
            on_error=self.error.emit,
        )
        cancel_check, was_cancelled, _ = _tracked_cancel_check(self._is_cancelled)
        try:
            self._begin_run()
            operation = {
                "export_gps": exif_editor.export_gps,
                "strip_gps": exif_editor.strip_gps,
                "strip_all": exif_editor.strip_all,
            }[self._operation]
            summary = operation(
                self._source,
                self._config,
                self._client,
                cancel_check=cancel_check,
                callbacks=callbacks,
            )
        except Exception as exc:  # noqa: BLE001
            self._emit_failure("L'opération EXIF a échoué", exc)
            return
        if was_cancelled():
            self.cancelled.emit()
        self.exif_edit_finished.emit(summary)


def connect_finished(worker: Any, slot: Any) -> bool:
    """Branche ``slot`` sur le premier signal ``*_finished`` présent, dans cet ordre."""
    if slot is None:
        return False
    for signal_name in FINISHED_SIGNAL_NAMES:
        signal = getattr(worker, signal_name, None)
        if signal is not None:
            signal.connect(slot)
            return True
    return False


def run_in_thread(
    worker: QObject,
    thread: QThread,
    terminal_signals: tuple[str, ...] = _DEFAULT_TERMINAL_SIGNALS,
) -> None:
    """Câble un Worker dans son QThread sans le démarrer.

    Le Worker ne doit avoir aucun parent Qt (un parent déclenche une
    ``ValueError`` avant tout déplacement). Seul un signal terminal
    (``*_finished`` ou ``cancelled``, pas ``error``) quitte le thread et
    déclenche ``worker.deleteLater`` à sa terminaison ; tout échec fatal d'un
    Worker doit donc émettre un signal terminal.
    """
    parent_getter = getattr(worker, "parent", None)
    if callable(parent_getter) and parent_getter() is not None:
        raise ValueError(
            "Impossible de déplacer un worker possédant un parent vers un QThread."
        )
    run_slot = getattr(worker, "run", None)
    if not callable(run_slot):
        raise TypeError("Le worker doit exposer une méthode appelable 'run'.")

    def _finish(*_args: Any) -> None:
        thread.quit()

    connected = 0
    for signal_name in terminal_signals:
        signal = getattr(worker, signal_name, None)
        if signal is not None:
            signal.connect(_finish)
            connected += 1
    if connected == 0:
        raise ValueError(
            f"Aucun signal terminal trouvé sur {type(worker).__name__}."
        )

    worker.moveToThread(thread)
    thread.started.connect(run_slot)
    thread.finished.connect(worker.deleteLater)