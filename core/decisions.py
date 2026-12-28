"""Décisions de l'utilisateur sur les photographies.

``DecisionStore`` est un objet **modifiable**, destiné au thread principal et
jamais transmis directement à un Worker : les Workers reçoivent une copie
immuable et indépendante (``DecisionSnapshot``). Ce module n'assure aucune
persistance disque ; l'éventuel enregistrement des décisions relève de la
couche applicative.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable, Mapping
from types import MappingProxyType

from core.models import DatasetReport, PhotoStatus, ReadResult

LOGGER = logging.getLogger(__name__)


def _validate_photo_status(status: object) -> PhotoStatus:
    if not isinstance(status, PhotoStatus):
        raise TypeError(
            f"status doit être une instance de PhotoStatus "
            f"(reçu {type(status).__name__} : {status!r})."
        )
    return status


class DecisionStore:
    """Stockage modifiable des statuts de décision, clé = ``relative_path``.

    À l'initialisation, les photographies ``ReadResult.UNREADABLE`` reçoivent
    le statut verrouillé ``PhotoStatus.UNUSABLE`` et toutes les autres
    reçoivent ``PhotoStatus.TO_REVIEW``.
    """

    def __init__(self, report: DatasetReport) -> None:
        self._lock = threading.RLock()
        statuses: dict[str, PhotoStatus] = {}
        unusable: set[str] = set()
        for photo in report.photos:
            if photo.relative_path in statuses:
                raise ValueError(
                    f"Chemin relatif dupliqué dans report.photos : {photo.relative_path!r}"
                )
            if photo.read_result == ReadResult.UNREADABLE:
                statuses[photo.relative_path] = PhotoStatus.UNUSABLE
                unusable.add(photo.relative_path)
            else:
                statuses[photo.relative_path] = PhotoStatus.TO_REVIEW
        self._statuses: dict[str, PhotoStatus] = statuses
        self._unusable: frozenset[str] = frozenset(unusable)

    def status_of(self, relative_path: str) -> PhotoStatus:
        """Retourne le statut ; lève ``KeyError`` si le chemin est inconnu."""
        with self._lock:
            return self._statuses[relative_path]

    def set_status(self, paths: Iterable[str], status: PhotoStatus) -> None:
        """Applique un statut à plusieurs photographies de manière atomique.

        Un chemin inconnu lève ``KeyError`` avant toute modification. Les
        cibles au statut ``PhotoStatus.UNUSABLE`` ne sont jamais modifiables
        et sont ignorées sans exception, journalisées en ``DEBUG`` (les
        actions en lot sur une vue filtrée peuvent légitimement les inclure).
        Tenter de passer une photographie modifiable à
        ``PhotoStatus.UNUSABLE`` est également ignoré et journalisé une seule
        fois en ``WARNING``.
        """
        if isinstance(paths, (str, bytes, bytearray)):
            raise TypeError(
                "paths doit être un itérable de chemins, pas une chaîne unique."
            )
        target_status = _validate_photo_status(status)
        target_paths = tuple(paths)

        with self._lock:
            for path in target_paths:
                if path not in self._statuses:
                    raise KeyError(
                        f"Photographie inconnue du DecisionStore : {path!r}"
                    )

            if target_status == PhotoStatus.UNUSABLE:
                modifiable = [
                    path for path in target_paths if path not in self._unusable
                ]
                if modifiable:
                    LOGGER.warning(
                        "Le statut unusable est réservé aux fichiers unreadable "
                        "(%d ignoré(s) : %s)",
                        len(modifiable),
                        ", ".join(modifiable[:10]),
                    )
                return

            for path in target_paths:
                if path in self._unusable:
                    LOGGER.debug("Statut unusable non modifiable pour %s", path)
                    continue
                self._statuses[path] = target_status

    def materialize_implicit_kept(self) -> None:
        """Convertit tous les statuts « À examiner » en « Conservée ».

        Appelée lors du passage à la préparation : toutes les photographies
        encore au statut ``PhotoStatus.TO_REVIEW`` (c'est-à-dire ni rejetées
        ni ``PhotoStatus.UNUSABLE``) deviennent ``PhotoStatus.KEPT``.
        """
        with self._lock:
            for path, status in self._statuses.items():
                if status == PhotoStatus.TO_REVIEW:
                    self._statuses[path] = PhotoStatus.KEPT

    def counts(self) -> dict[str, int]:
        """Retourne les compteurs pour chaque statut de ``PhotoStatus``."""
        with self._lock:
            counts = {status.value: 0 for status in PhotoStatus}
            for status in self._statuses.values():
                counts[status.value] += 1
            return counts

    def pending_count(self) -> int:
        """Retourne le nombre de photographies au statut « À examiner »."""
        return self.counts()[PhotoStatus.TO_REVIEW.value]

    def snapshot(self) -> DecisionSnapshot:
        """Retourne une copie immuable (``DecisionSnapshot``) des décisions."""
        with self._lock:
            return DecisionSnapshot(self._statuses)


class DecisionSnapshot:
    """Copie immuable indépendante des décisions, destinée aux Workers.

    Les statuts reçus sont validés et copiés dans un ``MappingProxyType`` en
    lecture seule. Les attributs de l'instance sont verrouillés. Contrairement
    à :meth:`DecisionStore.status_of`, ``status_of`` retourne ``None`` si le
    chemin est absent ; les accesseurs de listes retournent des tuples triés.
    """

    _statuses: Mapping[str, PhotoStatus]
    _sorted_items_cache: tuple[tuple[str, PhotoStatus], ...] | None
    _by_status_cache: dict[PhotoStatus, tuple[str, ...]]

    __slots__ = ("_by_status_cache", "_sorted_items_cache", "_statuses")

    def __init__(self, statuses: Mapping[str, PhotoStatus]) -> None:
        if not isinstance(statuses, Mapping):
            raise TypeError(
                f"statuses doit être un Mapping (reçu {type(statuses).__name__})."
            )
        validated: dict[str, PhotoStatus] = {}
        for path, status in statuses.items():
            if not isinstance(path, str):
                raise TypeError(
                    f"Les clés de DecisionSnapshot doivent être des str "
                    f"(reçu {type(path).__name__})."
                )
            validated[path] = _validate_photo_status(status)
        object.__setattr__(self, "_statuses", MappingProxyType(validated))
        object.__setattr__(self, "_sorted_items_cache", None)
        object.__setattr__(self, "_by_status_cache", {})

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(
            f"{type(self).__name__} est immuable : modification de {name!r} interdite."
        )

    def __delattr__(self, name: str) -> None:
        raise AttributeError(
            f"{type(self).__name__} est immuable : suppression de {name!r} interdite."
        )

    @property
    def statuses(self) -> Mapping[str, PhotoStatus]:
        """Mapping en lecture seule des statuts par ``relative_path``."""
        return self._statuses

    def status_of(self, relative_path: str) -> PhotoStatus | None:
        """Retourne le statut d'une photographie ou ``None`` si absente."""
        return self._statuses.get(relative_path)

    def items(self) -> tuple[tuple[str, PhotoStatus], ...]:
        """Retourne tous les couples ``(relative_path, statut)`` triés."""
        cached = self._sorted_items_cache
        if cached is None:
            cached = tuple(sorted(self._statuses.items()))
            object.__setattr__(self, "_sorted_items_cache", cached)
        return cached

    def _paths_with_status(self, target: PhotoStatus) -> tuple[str, ...]:
        cached = self._by_status_cache.get(target)
        if cached is None:
            cached = tuple(
                path for path, status in self.items() if status == target
            )
            self._by_status_cache[target] = cached
        return cached

    def kept_paths(self) -> tuple[str, ...]:
        """Retourne les chemins triés des photographies conservées."""
        return self._paths_with_status(PhotoStatus.KEPT)

    def rejected_paths(self) -> tuple[str, ...]:
        """Retourne les chemins triés des photographies rejetées."""
        return self._paths_with_status(PhotoStatus.REJECTED)

    def unusable_paths(self) -> tuple[str, ...]:
        """Retourne les chemins triés des photographies inutilisables."""
        return self._paths_with_status(PhotoStatus.UNUSABLE)

    def to_review_paths(self) -> tuple[str, ...]:
        """Retourne les chemins triés des photographies à examiner."""
        return self._paths_with_status(PhotoStatus.TO_REVIEW)

    def __contains__(self, relative_path: object) -> bool:
        return relative_path in self._statuses

    def __len__(self) -> int:
        return len(self._statuses)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, DecisionSnapshot):
            return NotImplemented
        return self._statuses == other._statuses

    def __hash__(self) -> int:
        return hash(self.items())

    def __repr__(self) -> str:
        return f"DecisionSnapshot(count={len(self._statuses)})"