"""Pool de processus ExifTool ``-stay_open`` persistants (sans Qt).

Chaque processus ``-stay_open`` appartient en exclusivité à un seul thread
consommateur : jamais deux ``execute()`` concurrents sur le même processus, et
aucune sérialisation inutile entre processus distincts. Les fonctions soumises
via :meth:`ExifToolReadPool.submit` reçoivent l'objet session en argument ; elles
peuvent y exécuter une commande ExifTool **puis** normaliser la réponse en Python
pendant que les autres processus du pool travaillent.

Garanties de cycle de vie :
- démarrage paresseux de chaque session au premier travail qui lui est confié ;
- avant chaque tâche, si la session n'est pas vivante (timeout ou arrêt
  prématuré lors de la commande précédente), l'ancienne est arrêtée confirmée et
  une session neuve est démarrée ;
- recyclage préventif après ``recycle_after_tasks`` tâches, uniquement **entre**
  deux tâches (jamais pendant une commande), afin de borner la mémoire Perl sur
  les très gros datasets ;
- ``close()`` idempotent : plus aucune soumission acceptée, travaux en file non
  commencés annulés, attente bornée des threads puis arrêt forcé des sessions
  encore bloquées via ``session.stop()``.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any, TypeVar

LOGGER = logging.getLogger(__name__)

_R = TypeVar("_R")

_JOIN_TIMEOUT_SECONDS = 15.0
_FORCE_STOP_JOIN_TIMEOUT_SECONDS = 5.0


class ExifToolReadPool:
    """Pool borné de sessions ExifTool persistantes, une par thread dédié."""

    def __init__(
        self,
        session_factory: Callable[[], Any],
        max_workers: int,
        *,
        recycle_after_tasks: int = 500,
        name_prefix: str = "exiftool-stay-open",
    ) -> None:
        if (
            isinstance(max_workers, bool)
            or not isinstance(max_workers, int)
            or max_workers < 1
        ):
            raise ValueError(f"max_workers invalide : {max_workers!r}")
        self._session_factory = session_factory
        self._max_workers = max_workers
        self._recycle_after_tasks = max(0, int(recycle_after_tasks))
        self._name_prefix = name_prefix
        # File interne non bornée : la rétropression est assurée par la fenêtre
        # bornée des appelants (map_bounded / _run_pool_tasks), ce qui garantit
        # que submit() ne bloque jamais le thread coordinateur.
        self._queue: queue.Queue[Any] = queue.Queue()
        self._closing = threading.Event()
        self._lifecycle_lock = threading.RLock()
        self._started = False
        self._closed = False
        self._threads: list[threading.Thread] = []
        self._sessions: list[Any | None] = [None] * max_workers
        # Pré-chauffage individuel par worker (1 événement et 1 Future par index)
        # pour que chaque thread démarre SA session (jamais une tâche no-op
        # consommée plusieurs fois par un même thread rapide).
        self._warmup_events: list[threading.Event] = [
            threading.Event() for _ in range(max_workers)
        ]
        self._warmup_futures: list[Future[bool]] = [
            Future() for _ in range(max_workers)
        ]

    @classmethod
    def from_client(
        cls,
        client: Any,
        max_workers: int,
        *,
        timeout_seconds: float | None = None,
        recycle_after_tasks: int = 500,
    ) -> ExifToolReadPool:
        """Construit un pool dont les sessions proviennent de ``client.stay_open``."""

        def factory() -> Any:
            try:
                return client.stay_open(timeout_seconds=timeout_seconds)
            except TypeError:
                return client.stay_open()

        return cls(
            factory,
            max_workers,
            recycle_after_tasks=recycle_after_tasks,
        )

    @property
    def max_workers(self) -> int:
        return self._max_workers

    def __enter__(self) -> ExifToolReadPool:
        self.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _start_locked(self) -> None:
        """Démarre les threads internes (``_lifecycle_lock`` requis par l'appelant)."""
        if self._closed:
            raise RuntimeError("Impossible de redémarrer un pool ExifTool fermé.")
        if self._started:
            return
        for index in range(self._max_workers):
            thread = threading.Thread(
                target=self._worker_loop,
                args=(index,),
                name=f"{self._name_prefix}-{index}",
                daemon=True,
            )
            self._threads.append(thread)
            thread.start()
        self._started = True

    def start(self) -> None:
        """Démarre les threads consommateurs (sans lancer de processus ExifTool)."""
        with self._lifecycle_lock:
            self._start_locked()

    def submit(self, fn: Callable[[Any], _R]) -> Future[_R]:
        """Soumet ``fn(session)`` à un worker libre et retourne son ``Future`` (non bloquant)."""
        with self._lifecycle_lock:
            if self._closed or self._closing.is_set():
                raise RuntimeError("Pool ExifTool fermé : soumission refusée.")
            if not self._started:
                self._start_locked()
        future: Future[_R] = Future()
        self._queue.put_nowait((fn, future))
        return future

    def warm_up(self) -> list[Future[bool]]:
        """Lance en parallèle l'ouverture des ``max_workers`` processus ``-stay_open``.

        Chaque thread propriétaire ``index`` reçoit son propre signal de
        pré-chauffage et démarre **sa** session avant de consommer la file de
        commandes : on obtient bien ``max_workers`` processus démarrés en
        parallèle (et non ``max_workers`` tâches vides absorbées par un seul
        thread). L'éventuel pré-chauffage précédent terminé n'est pas relancé.
        """
        with self._lifecycle_lock:
            if self._closed or self._closing.is_set():
                raise RuntimeError("Pool ExifTool fermé : pré-chauffage refusé.")
            if not self._started:
                self._start_locked()
            for event, fut in zip(
                self._warmup_events, self._warmup_futures, strict=True
            ):
                if not fut.done():
                    event.set()
        return list(self._warmup_futures)

    def _worker_loop(self, index: int) -> None:
        session: Any | None = None
        tasks_since_start = 0
        try:
            warmup_event = self._warmup_events[index]
            warmup_future = self._warmup_futures[index]
            while True:
                if warmup_event.is_set() and not warmup_future.done():
                    try:
                        if session is None or not bool(
                            getattr(session, "is_running", True)
                        ):
                            session = self._replace_session(session)
                            tasks_since_start = 0
                        self._sessions[index] = session
                        warmup_future.set_result(True)
                    except BaseException as exc:  # noqa: BLE001 — remonté au Future
                        warmup_future.set_exception(exc)
                try:
                    fn, future = self._queue.get(timeout=0.1)
                except queue.Empty:
                    if self._closing.is_set():
                        break
                    continue
                if not future.set_running_or_notify_cancel():
                    continue
                try:
                    if session is None or not bool(
                        getattr(session, "is_running", True)
                    ):
                        session = self._replace_session(session)
                        tasks_since_start = 0
                    self._sessions[index] = session
                    result = fn(session)
                except BaseException as exc:  # noqa: BLE001 — propagé au Future
                    future.set_exception(exc)
                else:
                    future.set_result(result)
                finally:
                    tasks_since_start += 1
                    if (
                        session is not None
                        and self._recycle_after_tasks > 0
                        and tasks_since_start >= self._recycle_after_tasks
                    ):
                        session = self._stop_quietly(session)
                        self._sessions[index] = None
                        tasks_since_start = 0
        finally:
            self._stop_quietly(session)
            self._sessions[index] = None

    def _replace_session(self, old_session: Any | None) -> Any:
        if old_session is not None:
            self._stop_quietly(old_session)
        session = self._session_factory()
        session.start()
        return session

    @staticmethod
    def _stop_quietly(session: Any | None) -> None:
        if session is None:
            return
        try:
            session.stop()
        except Exception as exc:  # noqa: BLE001 — arrêt meilleur effort en nettoyage
            LOGGER.debug("Arrêt de session ExifTool signalé en erreur : %s", exc)

    def close(self) -> None:
        """Ferme le pool sans bloquer indéfiniment et arrête les processus."""
        with self._lifecycle_lock:
            if self._closed:
                return
            self._closed = True
            self._closing.set()

        # Annule les tâches encore en file (jamais commencées).
        while True:
            try:
                _fn, future = self._queue.get_nowait()
            except queue.Empty:
                break
            future.cancel()

        deadline_threads = list(self._threads)
        deadline = time.monotonic() + _JOIN_TIMEOUT_SECONDS
        for thread in deadline_threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)

        # Si un thread est encore bloqué dans execute(), on force l'arrêt de sa
        # session (celle-ci interrompt son processus et ses descripteurs).
        alive = [
            (index, thread)
            for index, thread in enumerate(deadline_threads)
            if thread.is_alive()
        ]
        for index, _thread in alive:
            session = self._sessions[index]
            self._stop_quietly(session)
        force_deadline = time.monotonic() + _FORCE_STOP_JOIN_TIMEOUT_SECONDS
        for _index, thread in alive:
            remaining = force_deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)
