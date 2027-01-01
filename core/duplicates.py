"""Détection des doublons binaires exacts en trois passes.

1. groupement par taille exacte (``size_bytes``, issue de ``st_size``) ;
2. pour les groupes d'au moins 2 fichiers, réutilisation de
   ``integrity_fingerprint`` comme ``quick_hash`` — aucun second accès au
   contenu ;
3. pour les sous-groupes en collision sur ``quick_hash`` (au moins 2 fichiers),
   calcul du SHA-256 complet.

Seuls les fichiers partageant un même ``sha256_full`` non vide forment des
doublons binaires exacts. Le SHA-256 complet n'est jamais calculé
systématiquement sur l'ensemble du dataset. Si l'empreinte partielle est
indisponible (``None`` ou vide) pour un fichier appartenant à un groupe de même
taille (>= 2), il est exclu de la deuxième passe, ajouté à ``excluded_files``
et signalé dans le journal (un fichier de taille unique est déjà écarté en
première passe). En troisième passe, un échec du SHA-256 complet ou une
modification concurrente détectée pendant la lecture est journalisé et le
fichier est ignoré pour les groupes finaux, sans figurer dans
``excluded_files``.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from core.models import DatasetReport, ReadResult
from core.parallelism import map_bounded_ordered
from readers.file_fingerprint import compute_sha256_full, stat_snapshot

LOGGER = logging.getLogger(__name__)

#: Marqueurs explicites de copie dans un nom de fichier : mots « copie »,
#: « copy », « duplicata » ou « duplicate » délimités (y compris entre
#: parenthèses/crochets ou suivis d'un suffixe numérique), ou nombre entre
#: parenthèses ``(n)`` (jamais le simple numéro de série, ex. ``IMG_0001.JPG``).
_COPY_NAME_MARKER = re.compile(
    r"(?:^|[\s._\-(\[])(?:copie|copy|duplicata|duplicate)(?:\d+)?(?:[\s._\-)\]]|$)|\(\d+\)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class FileIdentity:
    """Identité d'un fichier candidat au moment de l'analyse."""

    relative_path: str
    path: Path
    size_bytes: int
    mtime_ns: int
    integrity_fingerprint: str | None


@dataclass(frozen=True, slots=True)
class DuplicateScan:
    """Résultat immuable des trois passes.

    ``quick_hashes`` et ``sha256_fulls`` sont encapsulés dans
    ``MappingProxyType`` et les collections sont converties en tuples.
    """

    #: quick_hash par relative_path — groupes de taille >= 2 avec empreinte
    #: partielle disponible.
    quick_hashes: Mapping[str, str]
    #: SHA-256 complet par relative_path — collisions de quick_hash hachées
    #: avec succès (partiel en cas d'annulation).
    sha256_fulls: Mapping[str, str]
    #: Fichiers d'un groupe de même taille (>= 2) exclus de la passe 2 faute
    #: d'empreinte partielle.
    excluded_files: tuple[str, ...]
    #: Groupes de doublons exacts : (sha256_full, (relative_path, ...)), triés ;
    #: vide en cas d'annulation.
    duplicate_groups: tuple[tuple[str, tuple[str, ...]], ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "quick_hashes", MappingProxyType(dict(self.quick_hashes)))
        object.__setattr__(self, "sha256_fulls", MappingProxyType(dict(self.sha256_fulls)))
        object.__setattr__(self, "excluded_files", tuple(self.excluded_files))
        object.__setattr__(
            self,
            "duplicate_groups",
            tuple((digest, tuple(paths)) for digest, paths in self.duplicate_groups),
        )


def _validate_unique_paths(identities: Sequence[FileIdentity]) -> None:
    seen: set[str] = set()
    for identity in identities:
        if identity.relative_path in seen:
            raise ValueError(
                f"Chemin relatif dupliqué dans identities : {identity.relative_path!r}"
            )
        seen.add(identity.relative_path)


def _make_progress_reporter(
    on_progress: Callable[[int, int], None] | None,
) -> Callable[[int, int], None]:
    last_state: tuple[int, int] | None = None

    def report(done: int, total: int) -> None:
        nonlocal last_state
        if on_progress is None:
            return
        state = (done, total)
        if state != last_state:
            last_state = state
            on_progress(done, total)

    return report


def _format_excluded_preview(excluded: Sequence[str], limit: int = 10) -> str:
    preview = [repr(path)[1:-1] for path in excluded[:limit]]
    remaining = len(excluded) - limit
    suffix = f" (+{remaining} autres)" if remaining > 0 else ""
    return ", ".join(preview) + suffix


def _collect_quick_hash_candidates(
    by_size: Mapping[int, list[FileIdentity]],
) -> tuple[dict[str, str], list[str], list[list[FileIdentity]]]:
    quick_hashes: dict[str, str] = {}
    excluded: list[str] = []
    colliding_groups: list[list[FileIdentity]] = []
    for group in by_size.values():
        if len(group) < 2:
            continue
        by_fp: dict[str, list[FileIdentity]] = {}
        for identity in group:
            fingerprint = identity.integrity_fingerprint
            if not fingerprint:
                excluded.append(identity.relative_path)
                continue
            quick_hashes[identity.relative_path] = fingerprint
            by_fp.setdefault(fingerprint, []).append(identity)
        for fp_group in by_fp.values():
            if len(fp_group) >= 2:
                colliding_groups.append(fp_group)
    return quick_hashes, excluded, colliding_groups


def _compute_verified_sha256_full(
    identity: FileIdentity,
    hash_fn: Callable[[Path], str | None],
    *,
    verify_identity: bool = False,
) -> str | None:
    """Calcule une fois le hash et vérifie l'identité par ``stat()`` avant/après.

    Avec ``verify_identity=True``, l'état préalable doit aussi correspondre à
    ``identity`` ; aucune seconde lecture complète n'est effectuée.
    """
    stat_before = stat_snapshot(identity.path)
    if verify_identity:
        if stat_before is None:
            LOGGER.warning("Stat préalable impossible pour %s", identity.relative_path)
            return None
        if stat_before != (identity.size_bytes, identity.mtime_ns):
            LOGGER.warning(
                "Fichier modifié avant le SHA-256 complet : %s", identity.relative_path
            )
            return None

    try:
        digest = hash_fn(identity.path)
    except OSError as exc:
        LOGGER.warning("SHA-256 complet indisponible pour %s : %s", identity.relative_path, exc)
        return None
    if not digest:
        LOGGER.warning("SHA-256 complet indisponible pour %s", identity.relative_path)
        return None

    if stat_before is not None:
        stat_after = stat_snapshot(identity.path)
        if stat_after is None or stat_after != stat_before:
            LOGGER.warning(
                "Fichier modifié pendant le SHA-256 complet : %s", identity.relative_path
            )
            return None
    return digest


def _build_duplicate_groups(
    sha256_fulls: Mapping[str, str],
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    groups: dict[str, list[str]] = {}
    for relative_path, digest in sha256_fulls.items():
        if digest:
            groups.setdefault(digest, []).append(relative_path)
    return tuple(
        (digest, tuple(sorted(paths)))
        for digest, paths in sorted(groups.items())
        if len(paths) >= 2
    )


def scan_duplicates(
    identities: Sequence[FileIdentity],
    detect: bool,
    cancel_check: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    full_hash_fn: Callable[[Path], str | None] | None = None,
    verify_identity: bool = False,
    max_workers: int | None = None,
) -> DuplicateScan:
    """Exécute les trois passes de détection de doublons.

    Si ``detect`` est faux, aucune passe n'a lieu : retourne un
    :class:`DuplicateScan` vide (``quick_hashes``, ``sha256_fulls``,
    ``excluded_files`` et ``duplicate_groups`` vides) sans appeler
    ``on_progress``.

    ``cancel_check`` est vérifié après la deuxième passe et en troisième passe
    avant chaque calcul de SHA-256 complet (ou avant chaque soumission de la
    fenêtre bornée lorsque ``max_workers`` > 1). En cas d'annulation,
    ``quick_hashes``, les ``sha256_fulls`` déjà calculés et
    ``excluded_files`` sont retournés, mais ``duplicate_groups`` reste vide
    ``()`` et le palier final de ``on_progress`` n'est pas appelé. La
    parallélisation de la passe 3 préserve l'ordre d'entrée des résultats et
    l'appel de ``on_progress`` sur le thread appelant.
    """
    if not detect:
        return DuplicateScan({}, {}, (), ())
    _validate_unique_paths(identities)

    report_progress = _make_progress_reporter(on_progress)
    total = len(identities)
    report_progress(0, total)

    # Passe 1 : groupement par taille exacte.
    by_size: dict[int, list[FileIdentity]] = {}
    for identity in identities:
        by_size.setdefault(identity.size_bytes, []).append(identity)

    # Passe 2 : quick_hash = empreinte partielle déjà calculée, sans relecture (groupes >= 2).
    quick_hashes, excluded, colliding_groups = _collect_quick_hash_candidates(by_size)
    if excluded:
        LOGGER.warning(
            "Analyse des doublons incomplète : %d fichier(s) sans empreinte partielle "
            "ne peuvent pas être comparés : %s",
            len(excluded),
            _format_excluded_preview(excluded),
        )
    report_progress(total // 2, total)
    if cancel_check is not None and cancel_check():
        LOGGER.info("Détection des doublons interrompue (annulation)")
        return DuplicateScan(quick_hashes, {}, tuple(excluded), ())

    # Passe 3 : SHA-256 complet uniquement pour les collisions de quick_hash.
    hash_fn = compute_sha256_full if full_hash_fn is None else full_hash_fn
    colliding_total = sum(len(group) for group in colliding_groups)
    colliding_done = 0
    base_done = total // 2
    remaining_units = total - base_done
    sha256_fulls: dict[str, str] = {}
    if max_workers is not None and (
        isinstance(max_workers, bool) or max_workers < 1
    ):
        raise ValueError(f"max_workers invalide : {max_workers!r}")

    if max_workers is not None and max_workers > 1 and colliding_groups:
        flat_collisions = [
            identity for group in colliding_groups for identity in group
        ]

        def hash_one(identity: FileIdentity) -> tuple[FileIdentity, str | None]:
            return (
                identity,
                _compute_verified_sha256_full(
                    identity,
                    hash_fn,
                    verify_identity=verify_identity,
                ),
            )

        def on_one_done(_outcome: tuple[FileIdentity, str | None]) -> None:
            nonlocal colliding_done
            colliding_done += 1
            if colliding_total > 0:
                report_progress(
                    base_done + (colliding_done * remaining_units) // colliding_total,
                    total,
                )

        outcome = map_bounded_ordered(
            hash_one,
            flat_collisions,
            max_workers=max_workers,
            cancel_check=cancel_check,
            on_complete=on_one_done,
        )
        for identity, digest in outcome.items:
            if digest is not None:
                sha256_fulls[identity.relative_path] = digest
        if outcome.cancelled or (cancel_check is not None and cancel_check()):
            LOGGER.info("Détection des doublons interrompue (annulation)")
            return DuplicateScan(quick_hashes, sha256_fulls, tuple(excluded), ())
    else:
        for group in colliding_groups:
            for identity in group:
                if cancel_check is not None and cancel_check():
                    LOGGER.info("Détection des doublons interrompue (annulation)")
                    return DuplicateScan(
                        quick_hashes, sha256_fulls, tuple(excluded), ()
                    )
                digest = _compute_verified_sha256_full(
                    identity,
                    hash_fn,
                    verify_identity=verify_identity,
                )
                colliding_done += 1
                if colliding_total > 0:
                    report_progress(
                        base_done
                        + (colliding_done * remaining_units) // colliding_total,
                        total,
                    )
                if digest is not None:
                    sha256_fulls[identity.relative_path] = digest

    duplicate_groups = _build_duplicate_groups(sha256_fulls)
    report_progress(total, total)
    return DuplicateScan(quick_hashes, sha256_fulls, tuple(excluded), duplicate_groups)


def duplicate_keeper_key(relative_path: str, mtime: float) -> tuple[bool, int, float, str]:
    """Ordre de préférence pour choisir l'original d'un groupe de doublons.

    Critères, du plus important au moins important : nom de fichier sans
    marqueur de copie (``_COPY_NAME_MARKER``) ; longueur du chemin relatif
    croissante ; ``mtime`` croissant (plus ancien d'abord, ``NaN`` traité
    comme le moins prioritaire) ; ordre alphabétique insensible à la casse
    (``relative_path.casefold()``). Si deux chemins ne diffèrent que par la
    casse avec un même ``mtime``, la clé est identique.
    """
    name = relative_path.replace("\\", "/").rsplit("/", 1)[-1]
    safe_mtime = float("inf") if math.isnan(mtime) else mtime
    return (
        bool(_COPY_NAME_MARKER.search(name)),
        len(relative_path),
        safe_mtime,
        relative_path.casefold(),
    )


def choose_duplicate_keeper(
    paths: Sequence[str], mtimes: Mapping[str, float]
) -> str | None:
    """Chemin de l'original à conserver, ou ``None`` si ``paths`` est vide.

    Aucun accès disque n'est effectué. Un chemin absent de ``mtimes`` reçoit
    ``0.0`` par défaut (traité comme le plus ancien). Le choix est indépendant
    de l'ordre de ``paths`` tant que les clés :func:`duplicate_keeper_key` sont
    distinctes ; en cas d'ex æquo, ``min()`` retient le premier élément de
    ``paths``.
    """
    if not paths:
        return None
    return min(
        paths,
        key=lambda path: duplicate_keeper_key(path, mtimes.get(path, 0.0)),
    )


@dataclass(frozen=True, slots=True)
class DuplicateGroupPlan:
    """Décision proposée pour un groupe de doublons binaires exacts."""

    keeper: str
    copies: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "copies", tuple(self.copies))


@dataclass(frozen=True, slots=True)
class DuplicatePlan:
    """Plan pur de résolution des doublons pour un rapport d'analyse."""

    groups: tuple[DuplicateGroupPlan, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "groups", tuple(self.groups))

    @property
    def keepers(self) -> frozenset[str]:
        return frozenset(group.keeper for group in self.groups)

    @property
    def rejected(self) -> frozenset[str]:
        return frozenset(copy for group in self.groups for copy in group.copies)

    @property
    def group_count(self) -> int:
        return len(self.groups)

    @property
    def file_count(self) -> int:
        return sum(1 + len(group.copies) for group in self.groups)

    @property
    def copy_count(self) -> int:
        return sum(len(group.copies) for group in self.groups)

    @property
    def resolved(self) -> bool:
        return bool(self.rejected)


EMPTY_DUPLICATE_PLAN = DuplicatePlan()


def plan_duplicate_resolution(report: DatasetReport) -> DuplicatePlan:
    """Construit le plan de résolution des doublons sans effet de bord."""
    if report.is_partial:
        return EMPTY_DUPLICATE_PLAN

    by_path = {photo.relative_path: photo for photo in report.photos}
    groups: list[DuplicateGroupPlan] = []
    for finding in report.findings:
        if finding.rule_id != "duplicate_exact":
            continue
        photos = [
            by_path[path]
            for path in finding.affected_files
            if path in by_path and by_path[path].read_result != ReadResult.UNREADABLE
        ]
        if len(photos) < 2:
            continue
        paths = [photo.relative_path for photo in photos]
        mtimes = {photo.relative_path: photo.mtime for photo in photos}
        keeper = choose_duplicate_keeper(paths, mtimes)
        if keeper is None:
            continue
        copies = tuple(path for path in paths if path != keeper)
        if not copies:
            continue
        groups.append(DuplicateGroupPlan(keeper=keeper, copies=copies))

    if not groups:
        return EMPTY_DUPLICATE_PLAN
    return DuplicatePlan(groups=tuple(groups))