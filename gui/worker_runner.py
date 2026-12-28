"""Coordination centralisée du thread worker unique de la fenêtre principale."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from enum import Enum, auto
from typing import Any

from PySide6.QtCore import QObject, QThread, Signal

from gui.workers import connect_finished, run_in_thread

LOGGER = logging.getLogger(__name__)

FATAL_ERROR_PREFIXES: tuple[str, ...] = (
    "L'analyse a échoué",
    "La préparation a échoué",
    "L'opération EXIF a échoué",
)


class WorkerTask(Enum):
    """Phase métier actuellement exécutée par le coordinateur."""

    IDLE = auto()
    ANALYSIS = auto()
    PREPARATION = auto()
    METASHAPE = auto()
    EXIF = auto()


class WorkerCoordinator(QObject):
    """Gère le cycle de vie d'un unique worker dans un ``QThread`` dédié.

    Ne manipule aucun widget et n'ouvre aucune boîte de dialogue : toute
    interaction UI passe par ses signaux ou ses propriétés d'état.
    """

    busy_changed = Signal(object)       # WorkerTask
    error_reported = Signal(str, bool)  # (message, fatal)
    cancel_announced = Signal()
    start_failed = Signal(str)          # message d'erreur interne à l'initialisation
    thread_finished = Signal()          # thread worker réellement terminé et nettoyé

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._thread: QThread | None = None
        self._worker: Any = None
        self._active_task: WorkerTask = WorkerTask.IDLE
        self._exif_operation: str | None = None
        self._cancel_requested: bool = False
        self._fatal_error: str | None = None
        self._closing: bool = False

    @property
    def active_task(self) -> WorkerTask:
        return self._active_task

    @property
    def exif_operation(self) -> str | None:
        return self._exif_operation

    @property
    def fatal_error(self) -> str | None:
        return self._fatal_error

    @property
    def cancel_requested(self) -> bool:
        return self._cancel_requested

    @property
    def closing(self) -> bool:
        return self._closing

    def is_thread_running(self) -> bool:
        return self._thread is not None and self._thread.isRunning()

    @property
    def is_busy(self) -> bool:
        """Vrai si une tâche est active ou si son thread tourne encore."""
        return self._active_task is not WorkerTask.IDLE or self.is_thread_running()

    @property
    def can_cancel(self) -> bool:
        """Vrai si le worker courant tourne et expose une annulation coopérative."""
        return (
            self.is_thread_running()
            and self._worker is not None
            and hasattr(self._worker, "cancel")
        )

    def begin_closing(self) -> None:
        self._closing = True

    def abort_closing(self) -> None:
        self._closing = False

    def start(
        self,
        task: WorkerTask,
        worker: Any,
        finished_slot: Any,
        slots: Mapping[str, object] | None = None,
        *,
        exif_operation: str | None = None,
    ) -> bool:
        """Démarre ``worker`` dans un nouveau thread ; refusé si le précédent ne s'arrête pas.

        ``cleanup()`` est tenté avant toute annonce ``busy_changed`` afin qu'un
        refus ne provoque aucune bascule fugace. ``busy_changed(task)`` est émis
        une fois le thread démarré pour que ``can_cancel`` reflète l'état réel.
        """
        if not self.cleanup():
            LOGGER.error("Un worker est encore actif : démarrage d'un nouveau worker refusé.")
            return False

        self._cancel_requested = False
        self._fatal_error = None
        thread = QThread(self)
        try:
            for name, slot in (slots or {}).items():
                getattr(worker, name).connect(slot)
            worker.error.connect(self._on_worker_error)
            connect_finished(worker, finished_slot)
            thread.finished.connect(
                lambda w=worker, t=thread: self._clear_finished_worker(w, t)
            )
            run_in_thread(worker, thread)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Impossible d'initialiser le worker")
            thread.deleteLater()
            self.start_failed.emit(f"Impossible de lancer l'opération : {exc}")
            return False
        self._active_task = task
        self._exif_operation = exif_operation if task is WorkerTask.EXIF else None
        self._thread = thread
        self._worker = worker
        thread.start()
        self.busy_changed.emit(task)
        return True

    def finish(self, task: WorkerTask) -> None:
        """Clôture ``task`` de manière idempotente et repasse à ``IDLE``."""
        if task is WorkerTask.EXIF:
            self._exif_operation = None
        if self._active_task is not task:
            return
        self._active_task = WorkerTask.IDLE
        self.busy_changed.emit(WorkerTask.IDLE)

    def cancel(self) -> None:
        """Demande l'annulation coopérative si le worker courant la supporte."""
        if not self.can_cancel:
            return
        self._cancel_requested = True
        self._worker.cancel()
        self.cancel_announced.emit()

    def cleanup(self) -> bool:
        """Annule et arrête le thread courant ; ``True`` s'il est terminé ou absent.

        Sinon (ex. Metashape, qui ne consulte pas l'indicateur d'annulation), la
        référence est conservée : détruire un QThread actif fait abandonner le processus.
        """
        if self._thread is None:
            return True
        if self._thread.isRunning():
            self.cancel()
        self._thread.quit()
        if not self._thread.wait(5000):
            LOGGER.warning("Le thread worker ne s'est pas terminé dans le délai imparti.")
            return False
        old_thread = self._thread
        self._thread = None
        self._worker = None
        old_thread.deleteLater()
        return True

    def _clear_finished_worker(self, worker: Any, thread: QThread | None = None) -> None:
        if self._worker is worker:
            self._worker = None
        if thread is not None and self._thread is thread:
            self._thread = None
        if thread is not None:
            thread.deleteLater()
        # Prévenir l'UI que le thread n'est plus en cours : ``finish()`` a déjà
        # annoncé ``IDLE``, mais les gardes ``is_busy`` restent vraies jusqu'ici.
        self.thread_finished.emit()

    def _on_worker_error(self, message: str) -> None:
        fatal = message.startswith(FATAL_ERROR_PREFIXES)
        # Un échec par fichier (JPG invalide, permission locale, résidu EXIF)
        # est une anomalie de données, pas une panne du worker : ERROR reste
        # réservé aux échecs globaux qui interrompent l'opération.
        if fatal:
            self._fatal_error = message
            LOGGER.error("Worker : %s", message)
        else:
            LOGGER.warning("Worker : %s", message)
        self.error_reported.emit(message, fatal)