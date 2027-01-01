"""Règles de portée « photo » : un Finding par fichier concerné."""

from __future__ import annotations

from core.models import GpsState, ReadResult, RuleContext, Scope, Severity
from rules.base_rule import BaseRule
from rules.messages import fr_number, fr_shutter, message_for


class UnreadableFileRule(BaseRule):
    """Signale les fichiers illisibles (``ReadResult.UNREADABLE``)."""

    rule_id = "unreadable_file"
    scope = Scope.PHOTO
    severity = Severity.PROBLEMATIQUE

    def evaluate(self, context: RuleContext) -> tuple:
        findings = []
        for photo in context.photos:
            if photo.read_result != ReadResult.UNREADABLE:
                continue
            findings.append(
                self.finding(
                    message=message_for(
                        self.rule_id, filename=photo.filename
                    ),
                    details={"read_error": photo.read_error},
                    affected_files=(photo.relative_path,),
                )
            )
        return tuple(findings)


class ExifWarningRule(BaseRule):
    """Signale les photos dont ``exif_warnings`` est non vide.

    Ce champ recueille notamment les avertissements ou erreurs EXIF
    remontés lors de la lecture.
    """

    rule_id = "exif_warning"
    scope = Scope.PHOTO
    severity = Severity.ATTENTION

    def evaluate(self, context: RuleContext) -> tuple:
        findings = []
        for photo in context.photos:
            if not photo.exif_warnings:
                continue
            findings.append(
                self.finding(
                    message=message_for(
                        self.rule_id, warnings=" ; ".join(photo.exif_warnings)
                    ),
                    details={"messages": tuple(photo.exif_warnings)},
                    affected_files=(photo.relative_path,),
                )
            )
        return tuple(findings)


class ApertureHighRule(BaseRule):
    """Signale une ouverture fermée (``aperture_f >= threshold``).

    Le seuil est ``analysis.aperture_warning_from`` (défaut ``16``), pour
    prévenir un risque possible de diffraction. Ignore
    ``aperture_f is None``.
    """

    rule_id = "aperture_high"
    scope = Scope.PHOTO
    severity = Severity.ATTENTION

    def evaluate(self, context: RuleContext) -> tuple:
        threshold = float(self.analysis_config(context).get("aperture_warning_from", 16))
        findings = []
        for photo in context.photos:
            if photo.aperture_f is None or photo.aperture_f < threshold:
                continue
            findings.append(
                self.finding(
                    message=message_for(
                        self.rule_id,
                        aperture=fr_number(photo.aperture_f, 1),
                        threshold=fr_number(threshold, 1),
                    ),
                    details={
                        "aperture_f": photo.aperture_f,
                        "threshold": threshold,
                    },
                    affected_files=(photo.relative_path,),
                )
            )
        return tuple(findings)


class IsoHighRule(BaseRule):
    """Signale une sensibilité ISO élevée (``iso >= threshold``).

    Le seuil est ``analysis.high_iso_warning_from`` (défaut ``1600``), pour
    prévenir un risque potentiel de bruit. Ignore ``iso is None``.
    """

    rule_id = "iso_high"
    scope = Scope.PHOTO
    severity = Severity.ATTENTION

    def evaluate(self, context: RuleContext) -> tuple:
        threshold = int(self.analysis_config(context).get("high_iso_warning_from", 1600))
        findings = []
        for photo in context.photos:
            if photo.iso is None or photo.iso < threshold:
                continue
            findings.append(
                self.finding(
                    message=message_for(self.rule_id, iso=photo.iso, threshold=threshold),
                    details={"iso": photo.iso, "threshold": threshold},
                    affected_files=(photo.relative_path,),
                )
            )
        return tuple(findings)


class SlowShutterRule(BaseRule):
    """Signale un temps d'exposition long par rapport au dataset.

    Se déclenche quand ``exposure_time_s >= max(slow_shutter_min_s,
    slow_shutter_factor * exposure_time_median_s)`` (défauts :
    ``0.0333`` s et ``4.0``). La médiane et l'effectif proviennent de
    ``context.stats`` ; si la médiane est ``None`` ou l'effectif
    inférieur à ``slow_shutter_min_sample`` (défaut ``10``), cette
    règle retourne ``()``.
    """

    rule_id = "slow_shutter"
    scope = Scope.PHOTO
    severity = Severity.ATTENTION

    def evaluate(self, context: RuleContext) -> tuple:
        config = self.analysis_config(context)
        min_s = float(config.get("slow_shutter_min_s", 0.0333))
        factor = float(config.get("slow_shutter_factor", 4.0))
        min_sample = int(config.get("slow_shutter_min_sample", 10))
        median_s = context.stats.exposure_time_median_s
        sample_count = context.stats.exposure_time_sample_count
        if median_s is None or sample_count < min_sample:
            return ()
        limit = max(min_s, factor * median_s)
        findings = []
        for photo in context.photos:
            if photo.exposure_time_s is None or photo.exposure_time_s < limit:
                continue
            findings.append(
                self.finding(
                    message=message_for(
                        self.rule_id,
                        exposure=fr_shutter(photo.exposure_time_s),
                        median=fr_shutter(median_s),
                    ),
                    details={
                        "exposure_time_s": photo.exposure_time_s,
                        "median_s": median_s,
                        "limit_s": limit,
                    },
                    affected_files=(photo.relative_path,),
                )
            )
        return tuple(findings)


class FlashFiredRule(BaseRule):
    """Signale les photos pour lesquelles le flash EXIF s'est déclenché.

    Ignore ``flash_fired is False`` et ``flash_fired is None`` (tag absent
    ou non interprétable).
    """

    rule_id = "flash_fired"
    scope = Scope.PHOTO
    severity = Severity.INFORMATION

    def evaluate(self, context: RuleContext) -> tuple:
        findings = []
        for photo in context.photos:
            if photo.flash_fired is not True:
                continue
            findings.append(
                self.finding(
                    message=message_for(self.rule_id),
                    details={"flash_fired": True},
                    affected_files=(photo.relative_path,),
                )
            )
        return tuple(findings)


class GpsIncompleteRule(BaseRule):
    """Signale les photos dont ``gps_state == GpsState.INCOMPLETE``.

    Cet état correspond aux métadonnées GPS présentes mais incomplètes
    ou non interprétables lors de la lecture EXIF.
    """

    rule_id = "gps_incomplete"
    scope = Scope.PHOTO
    severity = Severity.ATTENTION

    def evaluate(self, context: RuleContext) -> tuple:
        findings = []
        for photo in context.photos:
            if photo.gps_state != GpsState.INCOMPLETE:
                continue
            findings.append(
                self.finding(
                    message=message_for(self.rule_id, filename=photo.filename),
                    details={"gps_state": photo.gps_state.value},
                    affected_files=(photo.relative_path,),
                )
            )
        return tuple(findings)