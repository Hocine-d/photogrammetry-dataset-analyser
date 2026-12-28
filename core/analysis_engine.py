"""Moteur d'analyse : orchestration du pipeline.

``analysis_engine.py`` orchestre ; il ne contient aucune règle. Le moteur
(``core/``, ``readers/``, ``rules/``) n'importe jamais PySide6 et reste
exécutable en ligne de commande :

    python -m core.analysis_engine <dossier> --json <fichier>

Pipeline : scan → empreintes partielles → lecture ExifTool par lots →
lecture Pillow (parallélisée et bornée par un budget mémoire) → doublons en
trois passes (optionnelle) → PhotoRecord (et SHA-256 complet optionnel) →
règles (photo puis dataset, si analyse non annulée) → DatasetReport.
"""

from __future__ import annotations

import json
import logging
import os
import statistics
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from config import analysis_config_view, load_config
from core import APP_VERSION
from core.dataset_scanner import scan_dataset
from core.decisions import DecisionStore
from core.duplicates import (
    DuplicateScan,
    FileIdentity,
    _compute_verified_sha256_full,
    scan_duplicates,
)
from core.durable_io import fsync_directory
from core.exceptions import ConfigError
from core.models import (
    AnalysisStats,
    DatasetReport,
    DatedEntry,
    ExifToolRunStatus,
    Finding,
    GpsState,
    Orientation,
    PhotoRecord,
    ReadResult,
    RuleContext,
    ScanSummary,
    TemporalCohort,
)
from core.paths import extended_path
from core.report_serialization import report_to_json
from core.time_range import refine_with_subsec
from readers.exiftool_client import ExifToolClient
from readers.exiftool_reader import ExifData, ExifReadResult, read_exif_metadata
from readers.file_fingerprint import compute_integrity_fingerprint, compute_sha256_full
from readers.image_reader import (
    DecodeMemoryBudget,
    PillowReadResult,
    configure_pillow_limits,
    read_image,
)
from rules.base_rule import SWAP_ORIENTATION_TAGS
from rules.registry import DATASET_RULES, PHOTO_RULES

LOGGER = logging.getLogger(__name__)

#: Période (s) à laquelle l'annulation est re-testée pendant l'attente des tâches.
_CANCEL_POLL_S = 0.2
_DEFAULT_MAX_WORKERS = 8
_DEFAULT_DECODE_MEMORY_MB = 2048
_PILLOW_WINDOW_FACTOR = 2
_BYTES_PER_MIB = 1024 * 1024
_NS_PER_SECOND = 1_000_000_000
_CLI_ERROR_EXIT_CODE = 2
_STAGES_BASE = 3
_STAGES_WITH_DUPLICATES = 4

#: Correspondance extension (minuscule) → type de fichier ExifTool (``FileType``).
_EXTENSION_FILE_TYPES: dict[str, str] = {
    ".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".tif": "TIFF", ".tiff": "TIFF",
    ".bmp": "BMP", ".webp": "WEBP", ".heic": "HEIC", ".heif": "HEIC",
    ".cr2": "CR2", ".cr3": "CR3", ".nef": "NEF", ".arw": "ARW", ".dng": "DNG",
    ".rw2": "RW2", ".orf": "ORF", ".raf": "RAF",
}


def _extensions_file_types(extensions: Iterable[str]) -> frozenset[str]:
    types: set[str] = set()
    for ext in extensions:
        file_type = _EXTENSION_FILE_TYPES.get(str(ext).strip().lower())
        if file_type:
            types.add(file_type.upper())
    return frozenset(types)


def supported_file_types(config: Mapping[str, Any]) -> frozenset[str]:
    """Types ExifTool (en majuscules) reconnus pour les extensions configurées.

    Dérive l'ensemble à partir de ``scan.pixel_extensions`` et
    ``scan.metadata_only_extensions`` via ``_EXTENSION_FILE_TYPES`` (les
    extensions absentes de cette table sont ignorées).
    """
    scan_cfg = config.get("scan") or {}
    return _extensions_file_types(
        (
            *scan_cfg.get("pixel_extensions", ()),
            *scan_cfg.get("metadata_only_extensions", ()),
        )
    )


@dataclass
class AnalysisCallbacks:
    """Rappels optionnels de progression (rendus thread-safe par l'appelant)."""

    on_progress: Callable[[int, int], None] | None = None
    on_file: Callable[[PhotoRecord], None] | None = None
    on_finding: Callable[[Finding], None] | None = None
    on_error: Callable[[str], None] | None = None
    on_stage: Callable[[str], None] | None = None
    on_cancelled: Callable[[], None] | None = None


def _no_cancel() -> bool:
    return False


def _is_naive_datetime(dt: datetime) -> bool:
    return dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None


def build_cohorts(photos: Sequence[PhotoRecord]) -> tuple[TemporalCohort, ...]:
    """Construit les cohortes temporelles comparables.

    Les dates offset-aware forment une cohorte, les dates naïves une autre.
    Aucun Δt n'est jamais calculé entre les deux cohortes.
    """
    aware: list[DatedEntry] = []
    naive: list[DatedEntry] = []
    for photo in photos:
        if photo.datetime_original is None:
            continue
        refined = refine_with_subsec(photo.datetime_original, photo.subsec)
        entry = DatedEntry(
            relative_path=photo.relative_path,
            datetime_original=photo.datetime_original,
            refined=refined,
            subsec=photo.subsec,
        )
        if _is_naive_datetime(photo.datetime_original):
            naive.append(entry)
        else:
            aware.append(entry)
    cohorts: list[TemporalCohort] = []
    if aware:
        cohorts.append(TemporalCohort(base="offset-aware", entries=tuple(aware)))
    if naive:
        cohorts.append(TemporalCohort(base="naive", entries=tuple(naive)))
    return tuple(cohorts)


def _exposure_median(photos: Sequence[PhotoRecord]) -> float | None:
    values = [p.exposure_time_s for p in photos if p.exposure_time_s is not None]
    if not values:
        return None
    return float(statistics.median(values))


def _resolve_max_workers(analysis_cfg: Mapping[str, Any]) -> int:
    raw = analysis_cfg.get("max_workers")
    if raw is None:
        return min(_DEFAULT_MAX_WORKERS, os.cpu_count() or 1)
    if isinstance(raw, bool):
        raise ValueError(f"analysis.max_workers invalide : {raw!r}")
    workers = int(raw)
    if workers < 1:
        raise ValueError(f"analysis.max_workers doit valoir >= 1 (reçu : {raw!r})")
    return workers


def _resolve_decode_budget_bytes(analysis_cfg: Mapping[str, Any]) -> int:
    raw = analysis_cfg.get("max_decode_memory_mb", _DEFAULT_DECODE_MEMORY_MB)
    if isinstance(raw, bool):
        raise ValueError(f"analysis.max_decode_memory_mb invalide : {raw!r}")
    mb = int(raw)
    if mb < 1:
        raise ValueError(f"analysis.max_decode_memory_mb doit valoir >= 1 (reçu : {raw!r})")
    return mb * _BYTES_PER_MIB


def _resolve_max_image_pixels(analysis_cfg: Mapping[str, Any]) -> int | None:
    raw = analysis_cfg.get("max_image_pixels")
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"analysis.max_image_pixels invalide : {raw!r}")
    pixels = int(raw)
    if pixels < 1:
        raise ValueError(f"analysis.max_image_pixels doit valoir >= 1 ou null (reçu : {raw!r})")
    return pixels


class _ProgressCoordinator:
    """Agrège et borne la progression multi-étapes de manière thread-safe."""

    def __init__(
        self,
        total_units: int,
        on_progress: Callable[[int, int], None] | None,
    ) -> None:
        self._total_units = max(0, total_units)
        self._on_progress = on_progress
        self._lock = threading.Lock()
        self._done = 0

    def bump(self, step: int = 1) -> None:
        if step <= 0:
            return
        with self._lock:
            self._done += step
            current = min(self._done, self._total_units)
        if self._on_progress is not None:
            self._on_progress(current, self._total_units)

    def make_stage_reporter(
        self, budget_units: int
    ) -> tuple[Callable[[int, int], None], Callable[[], None]]:
        stage_lock = threading.Lock()
        reported = 0

        def on_stage_progress(done: int, total: int) -> None:
            nonlocal reported
            if total <= 0 or budget_units <= 0:
                return
            clamped = min(max(0, done), total)
            scaled = min(budget_units, (clamped * budget_units) // total)
            with stage_lock:
                step = scaled - reported
                if step <= 0:
                    return
                reported = scaled
            self.bump(step)

        def complete_stage() -> None:
            nonlocal reported
            if budget_units <= 0:
                return
            with stage_lock:
                remaining = budget_units - reported
                if remaining <= 0:
                    return
                reported = budget_units
            self.bump(remaining)

        return on_stage_progress, complete_stage


class AnalysisEngine:
    """Exécute l'analyse d'un dossier source."""

    def __init__(
        self,
        config: Mapping[str, Any],
        source: Path,
        client: ExifToolClient | None = None,
    ) -> None:
        self._config = config
        self._source = Path(source)
        self._client = client if client is not None else ExifToolClient.from_config(config)
        scan_cfg = config.get("scan") or {}
        self._metadata_only_extensions = frozenset(
            str(ext).strip().lower()
            for ext in scan_cfg.get("metadata_only_extensions", ())
        )
        self._metadata_only_types = _extensions_file_types(self._metadata_only_extensions)
        self._supported_types = supported_file_types(config)
        self._cancelled = False

    # -- point d'entrée ----------------------------------------------------

    def run(
        self,
        callbacks: AnalysisCallbacks | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> DatasetReport:
        """Analyse le dataset et retourne un DatasetReport (sauf erreur critique au balayage initial).

        En cas d'annulation coopérative, le rapport partiel est retourné avec
        ``is_partial = True`` et ``on_cancelled`` est appelé ; aucun signalement
        n'est conservé (règles interrompues et ``findings`` remis à ``()``) :
        des signalements calculés sur des données partielles seraient
        trompeurs.
        """
        callbacks = callbacks or AnalysisCallbacks()
        cancel = cancel_check or _no_cancel
        self._cancelled = False  # propre à chaque exécution : un moteur peut être relancé

        def emit_error(message: str, *, already_logged: bool = False) -> None:
            if not already_logged:
                LOGGER.error("%s", message)
            if callbacks.on_error is not None:
                callbacks.on_error(message)

        run_started = time.monotonic()
        stage_timer: dict[str, Any] = {"label": None, "t0": run_started}

        def end_stage() -> None:
            label = stage_timer["label"]
            if label is not None:
                LOGGER.info("Étape « %s » : %.1f s", label, time.monotonic() - stage_timer["t0"])
                stage_timer["label"] = None

        def stage(label: str) -> None:
            end_stage()
            stage_timer.update(label=label, t0=time.monotonic())
            if callbacks.on_stage is not None:
                callbacks.on_stage(label)

        # 1. Scan
        stage("Balayage du dossier…")
        scan = scan_dataset(self._source, self._config)
        analysis_cfg = self._config.get("analysis") or {}
        prep_cfg = self._config.get("preparation") or {}
        detect_duplicates = bool(analysis_cfg.get("detect_exact_duplicates", True))
        compute_full_sha = bool(prep_cfg.get("compute_full_sha256", False))

        candidate_count = len(scan.candidates)
        stages_count = _STAGES_WITH_DUPLICATES if detect_duplicates else _STAGES_BASE
        if compute_full_sha:
            stages_count += 1
        progress = _ProgressCoordinator(stages_count * candidate_count, callbacks.on_progress)

        # 2. Empreintes partielles — lecture ≤ 8192 octets par fichier
        stage("Calcul des empreintes d'intégrité…")
        identities, stat_errors = self._collect_identities(
            scan.candidates, cancel, emit_error, progress.bump
        )

        # 3. Lecture ExifTool par lots
        if not self._cancelled and identities:
            stage("Lecture des métadonnées EXIF…")
            exif_progress, complete_exif = progress.make_stage_reporter(candidate_count)
            exif_result = self._read_exif(identities, cancel, exif_progress)
            if exif_result.partial or cancel():
                self._cancelled = True
            else:
                complete_exif()
        elif self._cancelled:
            exif_result = ExifReadResult(
                data={},
                status=ExifToolRunStatus(
                    available=False, cause="analyse interrompue avant la lecture EXIF"
                ),
                partial=True,
            )
        else:
            exif_result = ExifReadResult(
                data={},
                status=ExifToolRunStatus(available=self._client.available),
                partial=False,
            )

        # 4. Lecture Pillow parallélisée (fichiers pixels uniquement)
        pillow_results: dict[str, PillowReadResult] = {}
        if not self._cancelled and identities:
            stage("Lecture des images…")
            pillow_progress, complete_pillow = progress.make_stage_reporter(candidate_count)
            pillow_results = self._read_images(
                identities, cancel, emit_error, pillow_progress, len(identities)
            )
            if not self._cancelled:
                complete_pillow()

        # 5. Doublons en trois passes
        duplicate_scan = DuplicateScan({}, {}, (), ())
        if not self._cancelled and identities and detect_duplicates:
            stage("Détection des doublons…")
            dup_progress, complete_dup = progress.make_stage_reporter(candidate_count)
            duplicate_scan = scan_duplicates(
                identities,
                detect=True,
                cancel_check=cancel,
                on_progress=dup_progress,
                verify_identity=True,
            )
            if not self._cancelled and not cancel():
                complete_dup()

        # Une annulation demandée pendant une étape précédente ne doit pas
        # laisser le pipeline enchaîner sur un rapport « complet ».
        if not self._cancelled and cancel():
            self._cancelled = True

        # 6. Construction des PhotoRecords (+ SHA-256 complet optionnel)
        if not self._cancelled and compute_full_sha and identities:
            stage("Calcul des empreintes SHA-256 complètes…")
            sha_progress, complete_sha = progress.make_stage_reporter(candidate_count)
        else:
            sha_progress, complete_sha = None, None

        photos, dates_missing, dates_unparseable = self._build_records(
            identities,
            stat_errors,
            exif_result,
            pillow_results,
            duplicate_scan,
            cancel,
            compute_full_sha256=compute_full_sha,
            sha_progress=sha_progress,
        )
        if not self._cancelled and cancel():
            self._cancelled = True
        if not self._cancelled and complete_sha is not None:
            complete_sha()

        end_stage()

        for photo in photos:
            if self._cancelled or cancel():
                self._cancelled = True
                break
            if callbacks.on_file is not None:
                callbacks.on_file(photo)
        if not self._cancelled and cancel():
            self._cancelled = True

        # 7. Règles — jamais exécutées sur une analyse partielle
        findings: tuple[Finding, ...] = ()
        if not self._cancelled:
            stats = AnalysisStats(
                exposure_time_median_s=_exposure_median(photos),
                exposure_time_sample_count=sum(
                    1 for p in photos if p.exposure_time_s is not None
                ),
                cohorts=build_cohorts(photos),
                dates_missing_count=dates_missing,
                dates_unparseable_count=dates_unparseable,
                exiftool=exif_result.status,
                ignored_files=scan.ignored_files,
            )
            context = RuleContext(
                config=analysis_config_view(self._config),
                photos=photos,
                stats=stats,
                findings=(),
            )
            if not self._cancelled and cancel():
                self._cancelled = True
            if not self._cancelled:
                findings = self._run_rules(context, emit_error, cancel_check=cancel)
            if not self._cancelled and cancel():
                self._cancelled = True
            if self._cancelled:
                findings = ()
            elif callbacks.on_finding is not None:
                for finding in findings:
                    if cancel():
                        self._cancelled = True
                        break
                    callbacks.on_finding(finding)
        if not self._cancelled and cancel():
            self._cancelled = True
        if self._cancelled:
            findings = ()

        LOGGER.info(
            "Analyse terminée en %.1f s (%d fichiers).",
            time.monotonic() - run_started,
            candidate_count,
        )
        resolved_name = Path(os.path.abspath(os.fspath(self._source))).name or "dataset"
        report = DatasetReport(
            source_path=self._source,
            default_dataset_name=resolved_name,
            generated_at=datetime.now(UTC),
            app_version=APP_VERSION,
            analysis_config=analysis_config_view(self._config),
            summary=ScanSummary(
                total_files_detected=candidate_count + len(scan.ignored_files),
                images_supported=candidate_count,
                non_image_files_ignored=len(scan.ignored_files),
                unreadable_files=sum(1 for p in photos if p.read_result == ReadResult.UNREADABLE),
                total_volume_bytes=sum(identity.size_bytes for identity in identities),
            ),
            photos=photos,
            findings=findings,
            ignored_files=scan.ignored_files,
            is_partial=self._cancelled,
        )
        if self._cancelled and callbacks.on_cancelled is not None:
            callbacks.on_cancelled()
        return report

    # -- étapes internes ---------------------------------------------------

    def _collect_identities(
        self,
        candidates: Sequence[Path],
        cancel: Callable[[], bool],
        emit_error: Callable[..., None],
        bump_progress: Callable[[int], None],
    ) -> tuple[list[FileIdentity], dict[str, str]]:
        identities: list[FileIdentity] = []
        stat_errors: dict[str, str] = {}
        for path in candidates:
            if cancel():
                self._cancelled = True
                break
            try:
                stat = extended_path(path).stat()
            except OSError as exc:
                msg = f"accès impossible ({exc.strerror or exc})"
                emit_error(f"{path.name} : {msg}")
                stat_errors[path.name] = msg
                bump_progress(1)
                continue
            identities.append(
                FileIdentity(
                    relative_path=path.name,
                    path=path,
                    size_bytes=stat.st_size,
                    mtime_ns=stat.st_mtime_ns,
                    integrity_fingerprint=compute_integrity_fingerprint(
                        path,
                        expected_identity=(stat.st_size, stat.st_mtime_ns),
                    ),
                )
            )
            bump_progress(1)
        return identities, stat_errors

    def _read_exif(
        self,
        identities: Sequence[FileIdentity],
        cancel: Callable[[], bool],
        on_batch_done: Callable[[int, int], None],
    ) -> ExifReadResult:
        paths = [identity.path for identity in identities]
        return read_exif_metadata(
            self._source,
            paths,
            self._client,
            cancel_check=cancel,
            on_batch_done=on_batch_done,
        )

    def _read_images(
        self,
        identities: Sequence[FileIdentity],
        cancel: Callable[[], bool],
        emit_error: Callable[..., None],
        on_image_progress: Callable[[int, int], None],
        total_images: int,
    ) -> dict[str, PillowReadResult]:
        analysis_cfg = self._config.get("analysis") or {}
        read_check_mode = str(analysis_cfg.get("read_check_mode", "full"))
        max_workers = _resolve_max_workers(analysis_cfg)
        configure_pillow_limits(_resolve_max_image_pixels(analysis_cfg))
        budget = DecodeMemoryBudget(_resolve_decode_budget_bytes(analysis_cfg))

        results: dict[str, PillowReadResult] = {}
        pending: dict[Future, Path] = {}
        window = max(2, _PILLOW_WINDOW_FACTOR * max_workers)
        processed = 0

        def advance() -> None:
            nonlocal processed
            processed += 1
            on_image_progress(processed, total_images)

        pixel_paths: list[Path] = []
        for identity in identities:
            if os.path.splitext(identity.relative_path)[1].lower() in self._metadata_only_extensions:
                advance()
            else:
                pixel_paths.append(identity.path)

        if not pixel_paths:
            return results

        candidates = iter(pixel_paths)
        exhausted = False
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            while True:
                while not exhausted and len(pending) < window:
                    if cancel():
                        self._cancelled = True
                        exhausted = True
                        break
                    path = next(candidates, None)
                    if path is None:
                        exhausted = True
                        break
                    pending[pool.submit(read_image, path, read_check_mode, budget)] = path
                if not pending:
                    break
                done, _ = wait(pending, timeout=_CANCEL_POLL_S, return_when=FIRST_COMPLETED)
                for finished in done:
                    self._collect_pillow(
                        finished, pending.pop(finished), results, emit_error, advance
                    )
                if not self._cancelled and cancel():
                    self._cancelled = True
                    exhausted = True
                if self._cancelled:
                    for future in [f for f in pending if f.cancel()]:
                        del pending[future]
        return results

    @staticmethod
    def _collect_pillow(
        future: Future,
        path: Path,
        results: dict[str, PillowReadResult],
        emit_error: Callable[..., None],
        advance: Callable[[], None],
    ) -> None:
        try:
            result = future.result()
        except Exception as exc:  # noqa: BLE001 — isolé par fichier
            LOGGER.exception("Lecture d'image en échec (%s) : %s", path.name, exc)
            emit_error(f"{path.name} : lecture d'image en échec ({exc})", already_logged=True)
            result = None
        if result is not None:
            results[path.name] = result
        advance()

    def _classify_read(
        self,
        rel: str,
        exif: ExifData | None,
        pillow: PillowReadResult | None,
    ) -> tuple[ReadResult, str | None, str | None, int | None, int | None]:
        ext = os.path.splitext(rel)[1].lower()
        if ext not in self._metadata_only_extensions and pillow is not None and pillow.decoded:
            return (
                ReadResult.OK,
                None,
                pillow.format or (exif.file_type if exif else None),
                pillow.width,
                pillow.height,
            )

        pillow_error = pillow.error if pillow is not None else "pixels non décodés"
        if exif is not None and exif.file_type and exif.width and exif.height:
            fmt = exif.file_type
            width, height = exif.width, exif.height
            fmt_upper = fmt.upper()
            if ext in self._metadata_only_extensions and fmt_upper in self._metadata_only_types:
                return ReadResult.METADATA_ONLY, "pixels non décodables par Pillow", fmt, width, height
            if fmt_upper not in self._supported_types:
                return (
                    ReadResult.UNSUPPORTED,
                    f"format {fmt} non exploitable par l'application",
                    fmt,
                    width,
                    height,
                )
            return ReadResult.UNREADABLE, pillow_error, fmt, width, height

        return (
            ReadResult.UNREADABLE,
            pillow_error or "aucune donnée minimale exploitable",
            None,
            None,
            None,
        )

    def _should_skip_partial(
        self,
        rel: str,
        exif: ExifData | None,
        pillow: PillowReadResult | None,
    ) -> bool:
        if not self._cancelled:
            return False
        ext = os.path.splitext(rel)[1].lower()
        if ext in self._metadata_only_extensions:
            return exif is None and pillow is None
        return pillow is None

    def _build_records(
        self,
        identities: Sequence[FileIdentity],
        stat_errors: Mapping[str, str],
        exif_result: ExifReadResult,
        pillow_results: Mapping[str, PillowReadResult],
        duplicate_scan: DuplicateScan,
        cancel: Callable[[], bool] | None = None,
        *,
        compute_full_sha256: bool = False,
        sha_progress: Callable[[int, int], None] | None = None,
    ) -> tuple[tuple[PhotoRecord, ...], int, int]:
        """Construit les PhotoRecords et détermine ``read_result``."""
        records: list[PhotoRecord] = []
        dates_missing = 0
        dates_unparseable = 0

        for rel, error_msg in stat_errors.items():
            if self._cancelled:
                continue
            dates_missing += 1
            records.append(
                PhotoRecord(
                    relative_path=rel,
                    filename=rel,
                    extension=os.path.splitext(rel)[1],
                    size_bytes=0,
                    mtime=0.0,
                    mtime_ns=0,
                    format=None,
                    width_raw=None,
                    height_raw=None,
                    width_effective=None,
                    height_effective=None,
                    orientation=None,
                    read_result=ReadResult.UNREADABLE,
                    read_error=error_msg,
                )
            )

        for identity in identities:
            rel = identity.relative_path
            exif: ExifData | None = exif_result.data.get(rel)
            pillow = pillow_results.get(rel)

            if self._should_skip_partial(rel, exif, pillow):
                continue

            read_result, read_error, fmt, width, height = self._classify_read(rel, exif, pillow)

            orientation_tag = exif.orientation_tag if exif else None
            width_eff: int | None
            height_eff: int | None
            if width is not None and height is not None:
                if orientation_tag in SWAP_ORIENTATION_TAGS:
                    width_eff, height_eff = height, width
                else:
                    width_eff, height_eff = width, height
                if width_eff > height_eff:
                    orientation = Orientation.LANDSCAPE
                elif width_eff < height_eff:
                    orientation = Orientation.PORTRAIT
                else:
                    orientation = Orientation.SQUARE_OR_OTHER
            else:
                width_eff = height_eff = None
                orientation = None

            datetime_original = exif.datetime_original if exif else None
            if datetime_original is None:
                if exif is not None and exif.datetime_parse_failed:
                    dates_unparseable += 1
                else:
                    dates_missing += 1

            records.append(
                PhotoRecord(
                    relative_path=rel,
                    filename=rel,
                    extension=os.path.splitext(rel)[1],
                    size_bytes=identity.size_bytes,
                    mtime=identity.mtime_ns / _NS_PER_SECOND,
                    mtime_ns=identity.mtime_ns,
                    format=fmt,
                    width_raw=width,
                    height_raw=height,
                    width_effective=width_eff,
                    height_effective=height_eff,
                    orientation=orientation,
                    read_result=read_result,
                    read_error=read_error,
                    integrity_fingerprint=identity.integrity_fingerprint,
                    quick_hash=duplicate_scan.quick_hashes.get(rel),
                    sha256_full=duplicate_scan.sha256_fulls.get(rel),
                    camera_make=exif.make if exif else None,
                    camera_model=exif.model if exif else None,
                    lens_model=exif.lens_model if exif else None,
                    focal_length_mm=exif.focal_length_mm if exif else None,
                    focal_length_35mm=exif.focal_length_35mm if exif else None,
                    aperture_f=exif.aperture_f if exif else None,
                    iso=exif.iso if exif else None,
                    exposure_time_s=exif.exposure_time_s if exif else None,
                    datetime_original=datetime_original,
                    subsec=exif.subsec if exif else None,
                    orientation_tag=orientation_tag,
                    white_balance=exif.white_balance if exif else None,
                    gps=exif.gps if exif else None,
                    gps_state=exif.gps_state if exif else GpsState.ABSENT,
                    exif_warnings=exif.warnings if exif else (),
                )
            )

        if compute_full_sha256 and not self._cancelled and records:
            records = self._enrich_full_sha256(records, stat_errors, cancel, sha_progress)

        return (
            tuple(sorted(records, key=lambda r: r.relative_path)),
            dates_missing,
            dates_unparseable,
        )

    def _enrich_full_sha256(
        self,
        records: list[PhotoRecord],
        stat_errors: Mapping[str, str],
        cancel: Callable[[], bool] | None,
        sha_progress: Callable[[int, int], None] | None,
    ) -> list[PhotoRecord]:
        """Enrichit les records ; chaque hash est vérifié sans seconde lecture."""
        total = len(records)
        done_count = 0
        indices_to_hash: list[int] = []
        for idx, rec in enumerate(records):
            if rec.sha256_full is not None or rec.relative_path in stat_errors:
                done_count += 1
            else:
                indices_to_hash.append(idx)

        if sha_progress is not None and done_count > 0:
            sha_progress(done_count, total)
        if not indices_to_hash:
            return records

        max_workers = _resolve_max_workers(self._config.get("analysis") or {})
        enriched = list(records)
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            pending: dict[Future, int] = {}
            iterator = iter(indices_to_hash)
            exhausted = False
            window = max(2, _PILLOW_WINDOW_FACTOR * max_workers)
            while True:
                while not exhausted and len(pending) < window:
                    if cancel is not None and cancel():
                        self._cancelled = True
                        exhausted = True
                        break
                    next_idx = next(iterator, None)
                    if next_idx is None:
                        exhausted = True
                        break
                    record = enriched[next_idx]
                    identity = FileIdentity(
                        relative_path=record.relative_path,
                        path=self._source / record.relative_path,
                        size_bytes=record.size_bytes,
                        mtime_ns=record.mtime_ns,
                        integrity_fingerprint=record.integrity_fingerprint,
                    )
                    pending[
                        pool.submit(
                            _compute_verified_sha256_full,
                            identity,
                            compute_sha256_full,
                            verify_identity=True,
                        )
                    ] = next_idx
                if not pending:
                    break
                done, _ = wait(pending, timeout=_CANCEL_POLL_S, return_when=FIRST_COMPLETED)
                for fut in done:
                    idx = pending.pop(fut)
                    digest = fut.result()
                    if digest is not None:
                        enriched[idx] = replace(enriched[idx], sha256_full=digest)
                    done_count += 1
                    if sha_progress is not None:
                        sha_progress(done_count, total)
                if not self._cancelled and cancel is not None and cancel():
                    self._cancelled = True
                    exhausted = True
                if self._cancelled:
                    for fut in [f for f in pending if f.cancel()]:
                        del pending[fut]
        return enriched

    @staticmethod
    def _run_rules(
        context: RuleContext,
        emit_error: Callable[..., None],
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[Finding, ...]:
        """Exécute les règles photo puis dataset ; chaque règle est isolée.

        S'arrête entre deux règles dès que ``cancel_check()`` devient vrai.
        """
        findings: list[Finding] = list(context.findings)
        ctx = context
        stopped = False

        def evaluate_group(rules: Sequence[Any], per_rule_refresh: bool) -> None:
            nonlocal ctx, stopped
            for rule in rules:
                if cancel_check is not None and cancel_check():
                    stopped = True
                    return
                try:
                    produced = tuple(rule.evaluate(ctx))
                except Exception as exc:  # noqa: BLE001 — règle isolée
                    LOGGER.exception("La règle %s a échoué", rule.rule_id)
                    emit_error(f"La règle {rule.rule_id} a échoué : {exc}", already_logged=True)
                    continue
                if produced:
                    findings.extend(produced)
                    if per_rule_refresh:
                        ctx = replace(ctx, findings=tuple(findings))

        evaluate_group(PHOTO_RULES, per_rule_refresh=False)
        if not stopped and len(findings) != len(context.findings):
            ctx = replace(ctx, findings=tuple(findings))
        if not stopped:
            evaluate_group(DATASET_RULES, per_rule_refresh=True)
        return tuple(findings)


def _write_json_atomic(target: Path, payload: Any) -> None:
    if target.is_symlink():
        raise OSError(f"Refus d'écrire sur un lien symbolique : {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".report_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, allow_nan=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
        fsync_directory(target.parent)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def main(argv: Sequence[str] | None = None) -> int:
    """Point d'entrée : ``python -m core.analysis_engine <dossier> --json <fichier>``."""
    import argparse

    from core.logging_setup import setup_logging

    parser = argparse.ArgumentParser(
        prog="python -m core.analysis_engine",
        description="Analyse un dossier de photographies (moteur sans interface).",
    )
    parser.add_argument("dossier", type=Path, help="dossier source contenant les photographies")
    parser.add_argument("--json", type=Path, required=True, help="fichier JSON de sortie")
    args = parser.parse_args(argv)

    try:
        config = load_config()
    except (ConfigError, OSError) as exc:
        print(f"Configuration invalide : {exc}", file=sys.stderr)
        return _CLI_ERROR_EXIT_CODE

    setup_logging(config, console=True)
    source = Path(os.path.abspath(os.fspath(args.dossier)))
    LOGGER.info("Analyse CLI — version %s, dossier %s", APP_VERSION, source)

    if not source.is_dir():
        print(f"Le dossier {source} n'existe pas.", file=sys.stderr)
        return _CLI_ERROR_EXIT_CODE
    try:
        scan = scan_dataset(source, config)
    except OSError as exc:
        print(f"Impossible de lire le dossier {source} : {exc}", file=sys.stderr)
        return _CLI_ERROR_EXIT_CODE
    if not scan.candidates:
        print("Aucune photographie prise en charge trouvée dans ce dossier.", file=sys.stderr)
        return _CLI_ERROR_EXIT_CODE

    report = AnalysisEngine(config, source).run()
    snapshot = DecisionStore(report).snapshot()
    payload = report_to_json(
        report,
        statuses={path: status.value for path, status in snapshot.items()},
    )
    try:
        _write_json_atomic(args.json, payload)
    except (OSError, ValueError, TypeError) as exc:
        print(f"Impossible d'écrire le rapport JSON {args.json} : {exc}", file=sys.stderr)
        return _CLI_ERROR_EXIT_CODE

    LOGGER.info("Rapport JSON écrit : %s", args.json)
    print(
        f"Analyse terminée : {report.summary.images_supported} photographies, "
        f"{len(report.findings)} signalements, rapport : {args.json}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())