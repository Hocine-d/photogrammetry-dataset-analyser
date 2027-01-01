"""Règles de portée « dataset » (un ``Finding`` par situation ou cohorte).

L'ordre d'enregistrement dans ``rules/registry.py`` est significatif :
``mixed_equipment`` est enregistrée après ``multi_camera`` et
``focal_variation`` et se déclenche sur la présence de leurs ``Finding``
dans ``context.findings``.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from typing import Any

from core.models import (
    DatedEntry,
    Finding,
    GpsState,
    Orientation,
    PhotoRecord,
    ReadResult,
    RuleContext,
    Scope,
    Severity,
    TemporalCohort,
)
from rules.base_rule import (
    SWAP_ORIENTATION_TAGS,
    BaseRule,
    camera_group,
    dimension_group,
    format_group_details,
    group_by_display,
    lens_group,
    white_balance_group,
)
from rules.messages import (
    fr_datetime,
    fr_duration,
    fr_number,
    median,
    message_for,
    round_to,
)


class MetadataOnlyFilesRule(BaseRule):
    """Au moins un fichier ``metadata_only`` ou ``unsupported``."""

    rule_id = "metadata_only_files"
    scope = Scope.DATASET
    severity = Severity.ATTENTION

    def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
        affected = [
            p for p in context.photos
            if p.read_result in (ReadResult.METADATA_ONLY, ReadResult.UNSUPPORTED)
        ]
        if not affected:
            return ()
        formats = Counter(p.format or "inconnu" for p in affected)
        results = Counter(p.read_result.value for p in affected)
        return (
            self.finding(
                message=message_for(self.rule_id, count=len(affected)),
                details={
                    "count": len(affected),
                    "formats": dict(sorted(formats.items())),
                    "results": dict(sorted(results.items())),
                    "file_results": {
                        p.relative_path: p.read_result.value for p in affected
                    },
                },
                affected_files=[p.relative_path for p in affected],
            ),
        )


class ExifAnalysisIncompleteRule(BaseRule):
    """ExifTool absent, en échec ou en timeout pour au moins un lot.

    Sans objet sur un dataset vide : aucun constat sans photographie concernée.
    """

    rule_id = "exif_analysis_incomplete"
    scope = Scope.DATASET
    severity = Severity.AVERTISSEMENT

    def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
        if not context.photos:
            return ()
        status = context.stats.exiftool
        if status.available and status.failed_batches == 0:
            return ()
        if not status.available:
            affected = [p.relative_path for p in context.photos]
            cause = status.cause or "ExifTool absent ou non fonctionnel"
        else:
            affected = list(status.affected_files)
            cause = status.cause or "au moins un lot en échec"
        return (
            self.finding(
                message=message_for(self.rule_id, cause=cause),
                details={
                    "cause": cause,
                    "failed_batches": status.failed_batches,
                    "affected": tuple(affected),
                },
                affected_files=affected,
            ),
        )


class ExifCoverageRule(BaseRule):
    """Couverture EXIF ; Attention si un champ clé manque.

    Champs clés : appareil (``Make`` + ``Model`` non vides),
    ``FocalLength``, ``DateTimeOriginal``.
    """

    rule_id = "exif_coverage"
    scope = Scope.DATASET
    severity = Severity.INFORMATION

    _OPTIONAL_FIELDS = (
        "lens_model", "focal_length_mm", "focal_length_35mm", "aperture_f",
        "iso", "exposure_time_s", "datetime_original", "white_balance",
        "flash_fired", "orientation_tag",
    )

    @staticmethod
    def _non_empty_text(value: str | None) -> bool:
        return bool(value and value.strip())

    def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
        photos = context.photos
        if not photos:
            return ()
        presence: dict[str, int] = {
            "camera": 0,
            "make": 0,
            "model": 0,
            **{field: 0 for field in self._OPTIONAL_FIELDS},
            "gps": 0,
        }
        key_missing: list[str] = []
        missing_key_fields: dict[str, tuple[str, ...]] = {}
        for photo in photos:
            has_make = self._non_empty_text(photo.camera_make)
            has_model = self._non_empty_text(photo.camera_model)
            has_camera = has_make and has_model
            presence["camera"] += int(has_camera)
            presence["make"] += int(has_make)
            presence["model"] += int(has_model)
            for field in self._OPTIONAL_FIELDS:
                if getattr(photo, field) is not None:
                    presence[field] += 1
            if photo.has_gps:
                presence["gps"] += 1
            missing: list[str] = []
            if not has_camera:
                missing.append("camera")
            if photo.focal_length_mm is None:
                missing.append("focal_length_mm")
            if photo.datetime_original is None:
                missing.append("datetime_original")
            if missing:
                missing_key_fields[photo.relative_path] = tuple(missing)
                key_missing.append(photo.relative_path)

        if not key_missing:
            summary = "présents sur toutes les photographies"
            severity = Severity.INFORMATION
        else:
            summary = f"absents ou incomplets sur {len(key_missing)} photographie(s) sur {len(photos)}"
            severity = Severity.ATTENTION

        return (
            self.finding(
                message=message_for(self.rule_id, summary=summary),
                details={
                    "presence": presence,
                    "missing_key_fields": missing_key_fields,
                    "total_photos": len(photos),
                    "dates_missing_count": context.stats.dates_missing_count,
                    "dates_unparseable_count": context.stats.dates_unparseable_count,
                },
                affected_files=key_missing,
                severity=severity,
            ),
        )


class FormatMixRule(BaseRule):
    """Plus d'un format réel parmi les photographies."""

    rule_id = "format_mix"
    scope = Scope.DATASET
    severity = Severity.ATTENTION

    def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
        formats: dict[str, dict[str, Any]] = {}
        for photo in context.photos:
            fmt = photo.format
            if not fmt:
                continue
            entry = formats.setdefault(fmt, {"count": 0, "volume_bytes": 0, "files": []})
            entry["count"] += 1
            entry["volume_bytes"] += photo.size_bytes
            entry["files"].append(photo.relative_path)
        if len(formats) <= 1:
            return ()
        return (
            self.finding(
                message=message_for(self.rule_id, count=len(formats)),
                details={
                    "formats": {
                        fmt: {"count": e["count"], "volume_bytes": e["volume_bytes"]}
                        for fmt, e in sorted(formats.items())
                    }
                },
                affected_files=sorted(f for e in formats.values() for f in e["files"]),
            ),
        )


class CameraSummaryRule(BaseRule):
    """Information : photos par appareil et par objectif.

    Recense appareils et objectifs dans ``details`` ; ``affected_files``
    et le compteur du message ne portent que sur les appareils.
    """

    rule_id = "camera_summary"
    scope = Scope.DATASET
    severity = Severity.INFORMATION

    def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
        cameras = group_by_display(context.photos, camera_group)
        lenses = group_by_display(context.photos, lens_group)
        if not cameras and not lenses:
            return ()
        return (
            self.finding(
                message=message_for(self.rule_id, count=len(cameras)),
                details={
                    "cameras": format_group_details(cameras),
                    "lenses": format_group_details(lenses),
                },
                affected_files=sorted(
                    f for group in cameras.values() for f in group["files"]
                ),
            ),
        )


class _MultiGroupVariationRule(BaseRule):
    """Base commune pour les règles de variation sur ``group_by_display``."""

    scope = Scope.DATASET
    severity = Severity.ATTENTION
    _include_counts_in_details: bool = True

    @staticmethod
    def _group_for(photo: PhotoRecord) -> Any:
        raise NotImplementedError

    def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
        groups = group_by_display(context.photos, self._group_for)
        if len(groups) <= 1:
            return ()
        details: dict[str, Any] = {"groups": format_group_details(groups)}
        if self._include_counts_in_details:
            details["counts"] = {
                group["display"]: len(group["files"])
                for group in groups.values()
            }
        return (
            self.finding(
                message=message_for(self.rule_id, count=len(groups)),
                details=details,
                affected_files=sorted(f for g in groups.values() for f in g["files"]),
            ),
        )


class MultiCameraRule(_MultiGroupVariationRule):
    """Plus d'un groupe d'appareils."""

    rule_id = "multi_camera"

    @staticmethod
    def _group_for(photo: PhotoRecord) -> Any:
        return camera_group(photo)


class MultiLensRule(_MultiGroupVariationRule):
    """Plus d'un groupe d'objectifs."""

    rule_id = "multi_lens"

    @staticmethod
    def _group_for(photo: PhotoRecord) -> Any:
        return lens_group(photo)


class FocalVariationRule(BaseRule):
    """Plus d'un groupe de focales > 0 (arrondies au pas configuré)."""

    rule_id = "focal_variation"
    scope = Scope.DATASET
    severity = Severity.ATTENTION

    def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
        rounding = float(self.analysis_config(context).get("focal_group_rounding_mm", 0.1))
        if not math.isfinite(rounding):
            rounding = 0.1
        groups: dict[float, dict[str, Any]] = {}
        equivalents: list[float] = []
        affected: list[str] = []
        for photo in context.photos:
            focal = photo.focal_length_mm
            if focal is None or not math.isfinite(focal) or focal <= 0:
                continue
            rounded = round_to(focal, rounding)
            entry = groups.setdefault(rounded, {"count": 0, "files": []})
            entry["count"] += 1
            entry["files"].append(photo.relative_path)
            affected.append(photo.relative_path)
            focal_35 = photo.focal_length_35mm
            if focal_35 is not None and math.isfinite(focal_35) and focal_35 > 0:
                equivalents.append(focal_35)
        if len(groups) <= 1:
            return ()
        return (
            self.finding(
                message=message_for(self.rule_id, count=len(groups)),
                details={
                    "groups": [
                        {
                            "focal_mm": value,
                            "count": entry["count"],
                            "files": tuple(entry["files"]),
                        }
                        for value, entry in sorted(groups.items())
                    ],
                    "focal_35mm_range": (
                        {"min": min(equivalents), "max": max(equivalents)}
                        if equivalents else None
                    ),
                },
                affected_files=affected,
            ),
        )


class MixedEquipmentRule(BaseRule):
    """``multi_camera`` ET ``focal_variation`` déclenchées toutes les deux."""

    rule_id = "mixed_equipment"
    scope = Scope.DATASET
    severity = Severity.AVERTISSEMENT

    def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
        rule_ids = {f.rule_id for f in context.findings}
        if "multi_camera" not in rule_ids or "focal_variation" not in rule_ids:
            return ()
        affected = {
            relative_path
            for finding in context.findings
            if finding.rule_id in ("multi_camera", "focal_variation")
            for relative_path in finding.affected_files
        }
        return (
            self.finding(
                message=message_for(self.rule_id),
                details={"sources": ("multi_camera", "focal_variation")},
                affected_files=sorted(affected),
            ),
        )


class MixedOrientationRule(BaseRule):
    """``landscape`` et ``portrait`` non vides (orientation effective)."""

    rule_id = "mixed_orientation"
    scope = Scope.DATASET
    severity = Severity.ATTENTION

    def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
        landscape = [p for p in context.photos if p.orientation == Orientation.LANDSCAPE]
        portrait = [p for p in context.photos if p.orientation == Orientation.PORTRAIT]
        if not landscape or not portrait:
            return ()
        rotated_tags = sum(
            1 for p in context.photos if p.orientation_tag in SWAP_ORIENTATION_TAGS
        )
        return (
            self.finding(
                message=message_for(self.rule_id),
                details={
                    "landscape_count": len(landscape),
                    "portrait_count": len(portrait),
                    "files_with_rotation_tag": rotated_tags,
                },
                affected_files=sorted(p.relative_path for p in landscape + portrait),
            ),
        )


class DimensionVariationRule(_MultiGroupVariationRule):
    """Plus d'un couple (largeur effective, hauteur effective)."""

    rule_id = "dimension_variation"

    @staticmethod
    def _group_for(photo: PhotoRecord) -> Any:
        return dimension_group(photo)


class ExposureDistributionRule(BaseRule):
    """Statistiques d'ouverture, d'ISO et de temps d'exposition.

    Fournit min, médiane, max et effectifs par valeur distincte.
    """

    rule_id = "exposure_distribution"
    scope = Scope.DATASET
    severity = Severity.INFORMATION

    @staticmethod
    def _distribution(values: Sequence[float]) -> dict[str, Any] | None:
        clean = [
            0.0 if isinstance(v, float) and v == 0.0 else v
            for v in values
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
        ]
        if not clean:
            return None
        raw_counts = Counter(clean)
        counts = {str(v): raw_counts[v] for v in sorted(raw_counts)}
        return {"min": min(clean), "median": median(clean), "max": max(clean), "counts": counts}

    def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
        apertures: list[float] = []
        isos: list[int] = []
        exposures: list[float] = []
        affected: list[str] = []
        for photo in context.photos:
            has_any = False
            if photo.aperture_f is not None and math.isfinite(photo.aperture_f):
                apertures.append(photo.aperture_f)
                has_any = True
            if photo.iso is not None:
                isos.append(photo.iso)
                has_any = True
            if photo.exposure_time_s is not None and math.isfinite(photo.exposure_time_s):
                exposures.append(photo.exposure_time_s)
                has_any = True
            if has_any:
                affected.append(photo.relative_path)
        if not affected:
            return ()
        return (
            self.finding(
                message=message_for(self.rule_id, count=len(affected)),
                details={
                    "aperture": self._distribution(apertures),
                    "iso": self._distribution(isos),
                    "exposure_time": self._distribution(exposures),
                },
                affected_files=affected,
            ),
        )


class WhiteBalanceVariationRule(_MultiGroupVariationRule):
    """Plus d'une valeur de balance des blancs parmi les photos renseignées."""

    rule_id = "white_balance_variation"
    _include_counts_in_details = False

    @staticmethod
    def _group_for(photo: PhotoRecord) -> Any:
        return white_balance_group(photo)


class GpsCoverageRule(BaseRule):
    """Taux de photos géolocalisées ; Attention si le dataset est mixte.

    Le dataset est mixte lorsqu'une partie seulement des photos a un GPS
    utilisable (``GpsState.OK``).
    """

    rule_id = "gps_coverage"
    scope = Scope.DATASET
    severity = Severity.INFORMATION

    def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
        photos = context.photos
        if not photos:
            return ()
        usable = sum(1 for p in photos if p.gps_state == GpsState.OK)
        incomplete = sum(1 for p in photos if p.gps_state == GpsState.INCOMPLETE)
        absent = len(photos) - usable - incomplete
        mixed = 0 < usable < len(photos)
        rate = (usable / len(photos)) * 100.0
        return (
            self.finding(
                message=message_for(
                    self.rule_id,
                    usable=usable,
                    total=len(photos),
                    rate=fr_number(rate, 1),
                ),
                details={
                    "usable": usable,
                    "incomplete": incomplete,
                    "absent": absent,
                    "rate_percent": round(rate, 1),
                },
                affected_files=[p.relative_path for p in photos if p.gps_state != GpsState.ABSENT]
                if mixed
                else [p.relative_path for p in photos if p.gps_state == GpsState.OK],
                severity=Severity.ATTENTION if mixed else Severity.INFORMATION,
            ),
        )


class CaptureSpanRule(BaseRule):
    """Plage de capture par cohorte temporelle comparable (au moins 2 photos)."""

    rule_id = "capture_span"
    scope = Scope.DATASET
    severity = Severity.INFORMATION

    def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
        findings: list[Finding] = []
        for cohort in context.stats.cohorts:
            if cohort.count < 2:
                continue
            start = cohort.entries[0].datetime_original
            end = cohort.entries[-1].datetime_original
            duration_s = (cohort.entries[-1].refined - cohort.entries[0].refined).total_seconds()
            findings.append(
                self.finding(
                    message=message_for(
                        self.rule_id,
                        count=cohort.count,
                        base=cohort.base_label,
                        start=fr_datetime(start),
                        end=fr_datetime(end),
                        duration=fr_duration(duration_s),
                    ),
                    details={
                        "base": cohort.base,
                        "count": cohort.count,
                        "start": start.isoformat(),
                        "end": end.isoformat(),
                        "duration_s": round(duration_s, 3),
                    },
                    affected_files=[e.relative_path for e in cohort.entries],
                )
            )
        return tuple(findings)


class CloseCapturesRule(BaseRule):
    """Paires consécutives au sein d'une même cohorte avec ``Δt <= seuil``."""

    rule_id = "close_captures"
    scope = Scope.DATASET
    severity = Severity.INFORMATION
    _MAX_PAIRS_IN_DETAILS = 500

    def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
        threshold = float(self.analysis_config(context).get("burst_interval_seconds", 1.0))
        if not math.isfinite(threshold) or threshold <= 0:
            return ()
        findings: list[Finding] = []
        for cohort in context.stats.cohorts:
            pairs = [
                (cohort.entries[i], cohort.entries[i + 1], delta)
                for i, delta in enumerate(cohort.deltas_s)
                if delta <= threshold
            ]
            if not pairs:
                continue
            findings.append(
                self.finding(
                    message=message_for(
                        self.rule_id,
                        pairs=len(pairs),
                        threshold=fr_number(threshold, 2),
                        base=cohort.base_label,
                    ),
                    details={
                        "base": cohort.base,
                        "pairs_count": len(pairs),
                        "threshold_s": threshold,
                        "pairs": [
                            {
                                "first": a.relative_path,
                                "second": b.relative_path,
                                "delta_s": round(delta, 3),
                            }
                            for a, b, delta in pairs[: self._MAX_PAIRS_IN_DETAILS]
                        ],
                    },
                    affected_files=sorted(
                        {e.relative_path for pair in pairs for e in pair[:2]}
                    ),
                )
            )
        return tuple(findings)


class BurstSeriesRule(BaseRule):
    """Séries intra-cohortes de photos consécutives avec ``Δt <= seuil``.

    Longueur minimale : ``burst_min_length`` ; agrège toutes les séries
    dans un seul ``Finding``.
    """

    rule_id = "burst_series"
    scope = Scope.DATASET
    severity = Severity.INFORMATION

    def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
        config = self.analysis_config(context)
        threshold = float(config.get("burst_interval_seconds", 1.0))
        min_length = int(config.get("burst_min_length", 3))
        if not math.isfinite(threshold) or threshold <= 0 or min_length < 2:
            return ()
        series: list[dict[str, Any]] = []
        affected: set[str] = set()
        for cohort in context.stats.cohorts:
            for run in self._runs(cohort, threshold, min_length):
                series.append(
                    {
                        "base": cohort.base,
                        "start": run[0].datetime_original.isoformat(),
                        "end": run[-1].datetime_original.isoformat(),
                        "length": len(run),
                        "files": tuple(e.relative_path for e in run),
                    }
                )
                affected.update(e.relative_path for e in run)
        if not series:
            return ()
        return (
            self.finding(
                message=message_for(
                    self.rule_id,
                    count=len(series),
                    min_length=min_length,
                    threshold=fr_number(threshold, 2),
                ),
                details={
                    "series": tuple(series),
                    "threshold_s": threshold,
                },
                affected_files=sorted(affected),
            ),
        )

    @staticmethod
    def _runs(cohort: TemporalCohort, threshold: float, min_length: int) -> list[list[DatedEntry]]:
        """Suites maximales d'au moins ``min_length`` entrées.

        Tout Δt intermédiaire de la suite est <= ``threshold``.
        """
        if not cohort.entries:
            return []
        runs: list[list[DatedEntry]] = []
        current: list[DatedEntry] = [cohort.entries[0]]
        for index, delta in enumerate(cohort.deltas_s):
            if delta <= threshold:
                current.append(cohort.entries[index + 1])
                continue
            if len(current) >= min_length:
                runs.append(current)
            current = [cohort.entries[index + 1]]
        if len(current) >= min_length:
            runs.append(current)
        return runs


class TimeRegularityRule(BaseRule):
    """Régularité temporelle par cohorte — Information, jamais davantage.

    Évalue les cohortes d'au moins ``regularity_run_min_length + 1`` photos.
    """

    rule_id = "time_regularity"
    scope = Scope.DATASET
    severity = Severity.INFORMATION

    @staticmethod
    def _round_delta(delta: float, rounding: float) -> float:
        return round(round(delta / rounding) * rounding, 3)

    def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
        config = self.analysis_config(context)
        run_min_length = int(config.get("regularity_run_min_length", 5))
        tolerance = float(config.get("regularity_tolerance_ratio", 0.2))
        break_factor = float(config.get("regularity_break_factor", 5.0))
        significant = float(config.get("regularity_significant_coverage", 0.2))
        if (
            run_min_length < 1
            or not math.isfinite(tolerance)
            or tolerance <= 0
            or not math.isfinite(break_factor)
            or break_factor <= 0
            or not math.isfinite(significant)
            or significant <= 0
        ):
            return ()

        findings: list[Finding] = []
        for cohort in context.stats.cohorts:
            if cohort.count < run_min_length + 1:
                continue
            findings.append(
                self._evaluate_cohort(
                    cohort, run_min_length, tolerance, break_factor, significant, context
                )
            )
        return tuple(findings)

    def _evaluate_cohort(
        self,
        cohort: TemporalCohort,
        run_min_length: int,
        tolerance: float,
        break_factor: float,
        significant: float,
        context: RuleContext,
    ) -> Finding:
        deltas = cohort.deltas_s
        positive = [d for d in deltas if d > 0]
        has_subsec = any(e.subsec for e in cohort.entries)
        if not positive:
            return self.finding(
                message=message_for(
                    "time_regularity_none", base=cohort.base_label
                ),
                details={
                    "base": cohort.base,
                    "count": cohort.count,
                    "reason": "no_positive_delta",
                },
                affected_files=[e.relative_path for e in cohort.entries],
                recommendation="",
            )

        delta_ref = median(positive)
        assert delta_ref is not None
        rounding = 0.1 if has_subsec else 1.0
        mode_counter = Counter(self._round_delta(d, rounding) for d in positive)
        max_count = max(mode_counter.values(), default=0)
        mode_value = min(
            (value for value, count in mode_counter.items() if count == max_count),
            default=None,
        )

        in_run = [d > 0 and abs(d - delta_ref) / delta_ref < tolerance for d in deltas]
        run_photos: set[str] = set()
        run_length = 0
        for index, flag in enumerate(in_run):
            if flag:
                run_length += 1
            else:
                if run_length >= run_min_length:
                    run_photos.update(
                        e.relative_path for e in cohort.entries[index - run_length : index + 1]
                    )
                run_length = 0
        if run_length >= run_min_length:
            run_photos.update(
                e.relative_path for e in cohort.entries[len(in_run) - run_length :]
            )

        coverage = len(run_photos) / cohort.count if cohort.count else 0.0
        breaks = [d for d in deltas if d > break_factor * delta_ref]

        secondary_counts: Counter[float] = Counter()
        secondary_photos: dict[float, set[str]] = {}
        for index, delta in enumerate(deltas):
            if in_run[index] or delta <= 0:
                continue
            key = self._round_delta(delta, rounding)
            secondary_counts[key] += 1
            secondary_photos.setdefault(key, set()).update(
                (cohort.entries[index].relative_path, cohort.entries[index + 1].relative_path)
            )
        significant_secondary = [
            {"delta_s": value, "count": count}
            for value, count in sorted(secondary_counts.items())
            if cohort.count > 0 and (len(secondary_photos[value]) / cohort.count) >= significant
        ]

        return self.finding(
            message=message_for(
                self.rule_id,
                median=fr_number(delta_ref, 2),
                coverage=fr_number(coverage * 100.0, 1),
                count=cohort.count,
                base=cohort.base_label,
            ),
            details={
                "base": cohort.base,
                "count": cohort.count,
                "delta_ref_s": round(delta_ref, 3),
                "mode_s": round(mode_value, 3) if mode_value is not None else None,
                "coverage_percent": round(coverage * 100.0, 1),
                "run_min_length": run_min_length,
                "significant": coverage >= significant,
                "secondary_regimes": tuple(significant_secondary),
                "breaks_count": len(breaks),
                "breaks_deltas_s": tuple(round(b, 3) for b in breaks),
                "photos_without_date_excluded": context.stats.photos_without_valid_date,
                "mode_rounding_s": rounding,
            },
            affected_files=sorted(run_photos) or [e.relative_path for e in cohort.entries],
            recommendation="La régularité est un indice de contexte, pas un critère de qualité.",
        )


class IgnoredFilesRule(BaseRule):
    """Au moins un fichier non image ou à extension non prise en charge."""

    rule_id = "ignored_files"
    scope = Scope.DATASET
    severity = Severity.INFORMATION

    @staticmethod
    def _extract_extension(name: str) -> str:
        basename = name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
        dot_index = basename.rfind(".")
        if dot_index <= 0 or dot_index == len(basename) - 1:
            return "(sans extension)"
        return basename[dot_index + 1 :].lower()

    def evaluate(self, context: RuleContext) -> tuple[Finding, ...]:
        ignored = context.stats.ignored_files
        if not ignored:
            return ()
        extensions = Counter(self._extract_extension(name) for name in ignored)
        return (
            self.finding(
                message=message_for(self.rule_id, count=len(ignored)),
                details={
                    "count": len(ignored),
                    "extensions": dict(sorted(extensions.items())),
                    "files": tuple(sorted(ignored)[:100]),
                },
                affected_files=(),
            ),
        )