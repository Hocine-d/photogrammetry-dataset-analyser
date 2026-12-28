"""Bloc Confidentialité / Édition EXIF — panneau GPS et métadonnées EXIF."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import ClassVar

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from gui.session import Session
from gui.ui_helpers import ClickableLabel, danger
from gui.worker_runner import WorkerCoordinator, WorkerTask
from gui.workers import ExifEditWorker
from gui.workflow_state import GPS_PERIMETER_ALL, WorkflowUiState
from services import exif_editor


def QInputDialog_getText(parent, title, label):  # noqa: N802 — point de mock conservé
    return QInputDialog.getText(parent, title, label)


class ExifPanel(QGroupBox):
    """Panneau de l'espace 4 « Rapports et édition métadonnées » : export GPS et suppression EXIF."""

    _BUSY_TOOLTIPS: ClassVar[dict[WorkerTask, str]] = {
        WorkerTask.EXIF: "Opération EXIF en cours : attendez sa fin.",
        WorkerTask.ANALYSIS: "Analyse en cours : les opérations EXIF sont indisponibles.",
        WorkerTask.PREPARATION: "Préparation en cours : les opérations EXIF sont indisponibles.",
        WorkerTask.METASHAPE: (
            "Opération Metashape en cours : les opérations EXIF sont indisponibles."
        ),
    }
    _DEFAULT_BUSY_TOOLTIP = (
        "Une opération est en cours : les opérations EXIF sont indisponibles."
    )

    status_message = Signal(str, object)
    analysis_invalidated = Signal()

    def __init__(
        self,
        session: Session,
        coordinator: WorkerCoordinator,
        parent=None,
        *,
        start_worker: Callable | None = None,
    ) -> None:
        super().__init__("GPS et métadonnées EXIF", parent)
        self._session = session
        self._coordinator = coordinator
        self._start_worker_fn = start_worker
        self._existing_gps_export: Path | None = None
        self._gps_export_source: Path | None = None
        self._gps_export_config: object | None = None
        self._gps_export_status_loaded = False
        self._workflow_state: WorkflowUiState | None = None
        self.hide()

        outer = QVBoxLayout(self)
        outer.setSpacing(8)

        # Bloc sûr — lecture seule : export GPS et périmètre courant.
        self.exif_safe_section = QFrame(self)
        self.exif_safe_section.setObjectName("exifSafeSection")
        self.exif_safe_section.setStyleSheet(
            "QFrame#exifSafeSection { background: #12233a; border: 1px solid #2f5f9f;"
            " border-radius: 8px; }"
        )
        safe_layout = QVBoxLayout(self.exif_safe_section)
        safe_layout.setContentsMargins(10, 8, 10, 8)
        safe_layout.setSpacing(6)
        safe_title = QLabel("Exports en lecture seule (sûr)")
        safe_title.setStyleSheet("color: #8ab4ff; font-weight: 600; background: transparent;")
        safe_layout.addWidget(safe_title)
        self.exif_gps_perimeter_label = QLabel(GPS_PERIMETER_ALL)
        self.exif_gps_perimeter_label.setStyleSheet("color: #9aa3b2; background: transparent;")
        self.exif_gps_perimeter_label.setToolTip(
            "Périmètre de l'export GPS : toutes les photographies présentes à la racine "
            "avant préparation ; après préparation, seules les photographies conservées "
            "y restent."
        )
        safe_layout.addWidget(self.exif_gps_perimeter_label)
        safe_row = QHBoxLayout()
        self.exif_export_button = QPushButton("Exporter les GPS")
        self.exif_export_button.clicked.connect(self._exif_export_gps)
        safe_row.addWidget(self.exif_export_button)
        safe_row.addStretch(1)
        self.exif_gps_export_label = ClickableLabel("⚠ Aucun export GPS")
        self.exif_gps_export_label.setTextFormat(Qt.PlainText)
        self.exif_gps_export_label.setStyleSheet(
            "color: #f0b429; background: transparent;"
        )
        self.exif_gps_export_label.setCursor(Qt.PointingHandCursor)
        self.exif_gps_export_label.setToolTip(
            "Aucun export GPS exploitable trouvé pour ce dataset."
        )
        self.exif_gps_export_label.clicked.connect(self._open_existing_gps_export)
        safe_row.addWidget(self.exif_gps_export_label)
        safe_layout.addLayout(safe_row)
        outer.addWidget(self.exif_safe_section)

        self.exif_alert_label = QLabel("")
        self.exif_alert_label.setObjectName("exifAlert")
        self.exif_alert_label.setWordWrap(True)
        self.exif_alert_label.setStyleSheet(
            "color: #fbbf24; background: #3a2c14; border: 1px solid #6b4e16;"
            " border-radius: 8px; padding: 6px;"
        )
        self.exif_alert_label.hide()
        outer.addWidget(self.exif_alert_label)

        # Rangée à hauteur fixe réservée à la progression (aucune « respiration »
        # de la fenêtre) ; l'avertissement d'irréversibilité vit dans le bloc
        # dangereux sous les deux boutons de suppression.
        self.exif_progress_row = QWidget()
        self.exif_progress_row.setObjectName("exifProgressRow")
        self.exif_progress_row.setStyleSheet(
            "QWidget#exifProgressRow { background: transparent; border: none; }"
        )
        self.exif_progress_row.setFixedHeight(32)
        row = QHBoxLayout(self.exif_progress_row)
        row.setContentsMargins(0, 0, 0, 0)
        self.exif_progress_bar = QProgressBar()
        self.exif_progress_bar.setTextVisible(False)
        self.exif_stage_label = QLabel("")
        self.exif_stage_label.setStyleSheet("color: #9aa3b2;")
        self.exif_cancel_button = QPushButton("Annuler")
        self.exif_cancel_button.clicked.connect(self._coordinator.cancel)
        row.addWidget(self.exif_progress_bar, 2)
        row.addWidget(self.exif_stage_label, 3)
        row.addWidget(self.exif_cancel_button)
        self.exif_progress_bar.hide()
        self.exif_stage_label.hide()
        self.exif_cancel_button.hide()

        # Bloc dangereux — suppressions irréversibles isolées visuellement.
        self.exif_danger_section = QFrame(self)
        self.exif_danger_section.setObjectName("exifDangerSection")
        self.exif_danger_section.setStyleSheet(
            "QFrame#exifDangerSection { background: #2a171a; border: 1px solid #7f1d1d;"
            " border-radius: 8px; }"
        )
        danger_layout = QVBoxLayout(self.exif_danger_section)
        danger_layout.setContentsMargins(10, 8, 10, 8)
        danger_layout.setSpacing(6)
        danger_title = QLabel("Suppressions EXIF irréversibles (modifient les fichiers d'origine)")
        danger_title.setWordWrap(True)
        danger_title.setStyleSheet("color: #fca5a5; font-weight: 600; background: transparent;")
        danger_layout.addWidget(danger_title)
        danger_row = QHBoxLayout()
        self.exif_strip_gps_button = danger(QPushButton("Supprimer les GPS"))
        self.exif_strip_gps_button.clicked.connect(self._exif_strip_gps)
        self.exif_strip_all_button = danger(QPushButton("Supprimer toutes les métadonnées"))
        self.exif_strip_all_button.clicked.connect(self._exif_strip_all)
        danger_row.addWidget(self.exif_strip_gps_button)
        danger_row.addWidget(self.exif_strip_all_button)
        danger_row.addStretch(1)
        danger_layout.addLayout(danger_row)
        self.exif_info_label = QLabel(
            "Les opérations de suppression des métadonnées sont irréversibles : "
            "faites une sauvegarde avant."
        )
        self.exif_info_label.setWordWrap(True)
        self.exif_info_label.setStyleSheet("color: #f0b429; background: transparent;")
        self.exif_info_label.setToolTip(
            "Supprimer les GPS ou tout l'EXIF modifie définitivement les fichiers "
            "d'origine. Aucune copie n'est conservée par l'application."
        )
        danger_layout.addWidget(self.exif_info_label)
        # Décalage de 17 px vers le bas du bloc rouge (et de son contenu).
        self.exif_danger_container = QWidget(self)
        self.exif_danger_container.setObjectName("exifDangerContainer")
        self.exif_danger_container.setStyleSheet(
            "QWidget#exifDangerContainer { background: transparent; border: none; }"
        )
        danger_container_layout = QVBoxLayout(self.exif_danger_container)
        danger_container_layout.setContentsMargins(0, 17, 0, 0)
        danger_container_layout.setSpacing(0)
        danger_container_layout.addWidget(self.exif_danger_section)
        outer.addWidget(self.exif_danger_container)
        outer.addWidget(self.exif_progress_row)

    def _resolve_gps_reports_dir(self, source: Path) -> Path:
        raw = "_prep"
        prep_conf = self._session.config.get("preparation", {})
        if hasattr(prep_conf, "get"):
            candidate = prep_conf.get("prep_dir", raw)
            if isinstance(candidate, str) and candidate.strip():
                raw = candidate.strip()
        target = Path(raw)
        if target.is_absolute():
            return target / "reports"
        return Path(source) / target / "reports"

    def _build_gps_export_confirmation_text(self) -> str:
        report = self._session.report
        source = Path(report.source_path) if report is not None else Path(".")
        reports_dir = self._resolve_gps_reports_dir(source)
        prep_dir = reports_dir.parent
        lines = [
            "Confirmer l'export des coordonnées GPS de toutes les photographies à la racine?",
            "",
            f'Dossier de destination: "{reports_dir}"',
            "",
            "Fichiers concernés (horodatés à la seconde, format AAAA-MM-JJ_HHhMMmSSs) :",
            "",
            "• Nouveau fichier CSV : geolocalisation_<dataset>_<horodatage>.csv",
            "• Journal de traçabilité (créé si absent, puis complété en ajout seul) : "
            f"{prep_dir / 'exif_edit_mapping.csv'}",
            "",
            "Les photographies ne sont pas modifiées. Les exports précédents ne sont pas supprimés.",
            "",
            "Voulez-vous continuer ?",
        ]
        return "\n".join(lines)

    def _exif_export_gps(self) -> None:
        if self._session.report is None or self._coordinator.is_busy:
            return
        answer = QMessageBox.question(
            self,
            "Exporter les GPS",
            self._build_gps_export_confirmation_text(),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if answer != QMessageBox.Yes:
            return
        self._run_exif_worker("export_gps")

    def _exif_strip_gps(self) -> None:
        if self._session.report is None or self._coordinator.is_busy:
            return
        existing = self._ensure_existing_gps_export()
        if existing is not None:
            confirm = QMessageBox.question(
                self, "Suppression des GPS",
                f"Un export GPS existe ({Path(existing).name}).\n\n"
                "Supprimer les coordonnées GPS de toutes les photos supportées (JPEG, TIFF) ? "
                "Cette opération est irréversible et aucune copie des images n'est conservée.",
            )
            if confirm == QMessageBox.Yes:
                self._run_exif_worker("strip_gps")
            return
        answer = QMessageBox.question(
            self, "Aucun export GPS",
            "Aucun export GPS n'a été effectué. Les coordonnées supprimées ne "
            "pourront pas être récupérées. Souhaitez-vous exporter avant ?",
            QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
        )
        if answer == QMessageBox.Cancel:
            return
        if answer == QMessageBox.Yes:
            QMessageBox.information(
                self,
                "Export GPS avant suppression",
                "L'export GPS va être lancé. Une fois l'export terminé, relancez "
                "« Supprimer les GPS » pour procéder à la suppression.",
            )
            self.status_message.emit(
                "Export GPS lancé avant suppression : relancez « Supprimer les GPS » "
                "une fois l'export terminé.",
                None,
            )
            self._run_exif_worker("export_gps")
            return
        confirm = QMessageBox.question(
            self, "Suppression des GPS",
            "Supprimer les coordonnées GPS de toutes les photos supportées (JPEG, TIFF) ? "
            "Cette opération est irréversible et aucune copie des images n'est conservée.",
        )
        if confirm == QMessageBox.Yes:
            self._run_exif_worker("strip_gps")

    def _exif_strip_all(self) -> None:
        if self._session.report is None or self._coordinator.is_busy:
            return
        warning = (
            "Cette opération est irréversible.\n"
            "Toutes les métadonnées EXIF (focale, orientation, modèle d'appareil, date, "
            "GPS, balance des blancs) seront supprimées des photographies JPEG.\n"
            "Aucune copie des images n'est conservée : faites une sauvegarde avant.\n\n"
            "Tapez « SUPPRIMER » pour confirmer :"
        )
        text, ok = QInputDialog_getText(
            self, "Suppression de tout l'EXIF — confirmation obligatoire", warning
        )
        if not ok:
            return
        if not exif_editor.check_strip_all_confirmation(text):
            QMessageBox.warning(
                self, "Confirmation refusée",
                "La saisie exacte de « SUPPRIMER » est obligatoire.",
            )
            return
        self._run_exif_worker("strip_all")

    def _apply_gps_export_indicator(self) -> None:
        existing = self._existing_gps_export
        if existing is not None:
            self.exif_gps_export_label.setText(
                "✓ Export GPS présent (" + Path(existing).name + ")"
            )
            self.exif_gps_export_label.setStyleSheet(
                "color: #22c55e; background: transparent;"
            )
            self.exif_gps_export_label.setToolTip(str(existing))
            return
        self.exif_gps_export_label.setText("⚠ Aucun export GPS")
        self.exif_gps_export_label.setStyleSheet(
            "color: #f0b429; background: transparent;"
        )
        self.exif_gps_export_label.setToolTip(
            "Aucun export GPS exploitable trouvé pour ce dataset."
        )

    def refresh_gps_export_indicator(
        self,
        *,
        source: Path | None = None,
        force: bool = False,
    ) -> None:
        """Met à jour la pastille d'export GPS sans relire le disque inutilement."""
        if source is None:
            report = self._session.report
            if report is None:
                self._gps_export_source = None
                self._gps_export_config = None
                self._existing_gps_export = None
                self._gps_export_status_loaded = False
                self._apply_gps_export_indicator()
                return
            source = Path(report.source_path)
        source = Path(source)
        config = self._session.config
        if (
            force
            or not self._gps_export_status_loaded
            or source != self._gps_export_source
            or config is not self._gps_export_config
        ):
            self._existing_gps_export = exif_editor.has_existing_gps_export(source, config)
            self._gps_export_source = source
            self._gps_export_config = config
            self._gps_export_status_loaded = True
        self._apply_gps_export_indicator()

    def _ensure_existing_gps_export(self) -> Path | None:
        self.refresh_gps_export_indicator()
        return self._existing_gps_export

    def _open_existing_gps_export(self) -> None:
        existing = self._ensure_existing_gps_export()
        if existing is None:
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(existing)))):
            self.status_message.emit(
                "Impossible d'ouvrir l'export GPS : " + str(existing), None
            )

    def apply_workflow_state(self, state: WorkflowUiState) -> None:
        """Applique périmètre GPS, alerte contextuelle et activation des actions."""
        self._workflow_state = state
        self.exif_gps_perimeter_label.setText(state.gps_export_perimeter)
        if state.exif_alert:
            self.exif_alert_label.setText(state.exif_alert)
            self.exif_alert_label.show()
        else:
            self.exif_alert_label.clear()
            self.exif_alert_label.hide()
        self.refresh_gps_export_indicator()
        enabled = bool(state.exif_actions_enabled)
        tooltip = "" if enabled else state.exif_tooltip
        for button in (
            self.exif_export_button,
            self.exif_strip_gps_button,
            self.exif_strip_all_button,
        ):
            button.setEnabled(enabled)
            button.setToolTip(tooltip)

    def refresh_enabled(self, busy_task: WorkerTask | None = None) -> None:
        """Active/désactive les actions EXIF et explique chaque désactivation."""
        self.refresh_gps_export_indicator()
        task = busy_task if busy_task is not None else self._coordinator.active_task
        if task is not WorkerTask.IDLE:
            enabled = False
            tooltip = self._BUSY_TOOLTIPS.get(task, self._DEFAULT_BUSY_TOOLTIP)
        elif self._coordinator.is_busy:
            enabled = False
            tooltip = self._DEFAULT_BUSY_TOOLTIP
        elif self._session.report is None:
            enabled = False
            tooltip = "Aucune analyse disponible : lancez d'abord une analyse."
        else:
            enabled = True
            tooltip = ""
        for button in (
            self.exif_export_button,
            self.exif_strip_gps_button,
            self.exif_strip_all_button,
        ):
            button.setEnabled(enabled)
            button.setToolTip(tooltip)

    def _exif_ui_busy(self) -> None:
        """Mode occupé : la progression s'affiche dans sa rangée dédiée."""
        self.exif_progress_bar.show()
        self.exif_stage_label.show()
        self.exif_cancel_button.show()
        self.exif_progress_bar.setValue(0)
        self.exif_stage_label.setText("Opération EXIF en cours…")
        tooltip = self._BUSY_TOOLTIPS[WorkerTask.EXIF]
        for button in (
            self.exif_export_button,
            self.exif_strip_gps_button,
            self.exif_strip_all_button,
        ):
            button.setEnabled(False)
            button.setToolTip(tooltip)

    def _exif_ui_idle(self) -> None:
        self.exif_progress_bar.hide()
        self.exif_stage_label.hide()
        self.exif_cancel_button.hide()
        self.refresh_enabled()

    def _run_exif_worker(self, operation: str) -> None:
        if self._session.report is None or self._coordinator.is_busy:
            return
        try:
            worker = ExifEditWorker(
                operation,
                Path(self._session.report.source_path),
                self._session.config,
                self._session.exiftool_client,
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "Opération EXIF", str(exc))
            return
        self._exif_ui_busy()
        extra_slots = {
            "exif_edit_progress": self._on_exif_progress,
            "cancelled": self._exif_cancelled,
        }
        if self._start_worker_fn is not None:
            started = self._start_worker_fn(
                worker,
                finished_slot=self._exif_finished,
                extra_slots=extra_slots,
            )
        else:
            started = self._coordinator.start(
                WorkerTask.EXIF,
                worker,
                self._exif_finished,
                slots=extra_slots,
                exif_operation=operation,
            )
        if started is False:
            self._exif_ui_idle()
            self.status_message.emit(
                "Impossible de démarrer l'opération EXIF : une opération est encore active.",
                None,
            )

    def _exif_cancelled(self) -> None:
        self._exif_ui_idle()
        op = self._coordinator.exif_operation
        if self._coordinator.closing:
            return
        if self._coordinator.fatal_error:
            self._coordinator.finish(WorkerTask.EXIF)
            if op in ("strip_gps", "strip_all"):
                self.analysis_invalidated.emit()
            QMessageBox.critical(
                self, "Opération EXIF en échec", self._coordinator.fatal_error
            )

    def _on_exif_progress(self, done: int, total: int, label: str | None = None) -> None:
        self.exif_progress_bar.setMaximum(max(total, 1))
        self.exif_progress_bar.setValue(done)
        if label:
            self.exif_stage_label.setText(label)

    def _show_gps_export_success_dialog(
        self, export_file: Path, title: str, text: str
    ) -> None:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.PlainText)
        box.setText(text)
        ok_button = box.addButton("OK", QMessageBox.ButtonRole.AcceptRole)
        open_button = box.addButton(
            "Ouvrir le dossier", QMessageBox.ButtonRole.ActionRole
        )
        box.setDefaultButton(ok_button)
        box.exec()
        if box.clickedButton() is open_button:
            folder = Path(export_file).resolve().parent
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                self.status_message.emit(
                    "Impossible d'ouvrir le dossier d'export : " + str(folder),
                    None,
                )

    def _exif_finished(self, summary) -> None:
        """Affiche le bilan de l'opération EXIF.

        Une suppression ayant traité ou fait échouer un fichier rend l'analyse
        obsolète : préparation bloquée jusqu'à une nouvelle analyse.
        """
        self._coordinator.finish(WorkerTask.EXIF)
        self._exif_ui_idle()
        if self._coordinator.closing:
            return
        title = {
            "export_gps": "Export des GPS",
            "strip_gps": "Suppression des GPS",
            "strip_all": "Suppression de tout l'EXIF",
        }.get(str(summary.operation), "Opération EXIF")
        message = (
            str(summary.processed_count) + " fichier(s) traité(s), "
            + str(summary.skipped_no_gps_count) + " sans GPS, "
            + str(summary.skipped_unsupported_count) + " non supporté(s), "
            + str(summary.failed_count) + " échec(s)."
        )
        cancelled = getattr(summary, "is_cancelled", self._coordinator.cancel_requested)
        global_error = str(getattr(summary, "global_error", "") or "")
        unprocessed_files = tuple(getattr(summary, "unprocessed_files", ()) or ())
        export_file = getattr(summary, "export_file", None)
        export_missing = (
            summary.operation == "export_gps"
            and export_file is None
            and not cancelled
        )
        global_failure = bool(global_error) or export_missing
        state = (
            "en échec" if global_failure
            else "interrompue" if cancelled
            else "terminée"
        )
        if global_error:
            message = global_error + "\n" + message
        elif export_missing:
            message = "Export GPS : aucun fichier n'a été créé.\n" + message

        details = []
        if summary.operation == "export_gps":
            export_label = (
                str(export_file) if export_file is not None else "aucun fichier créé"
            )
            details.append("Export : " + export_label)
        details.append("Traçabilité : " + str(summary.mapping_file))
        if unprocessed_files:
            shown = ", ".join(unprocessed_files[:10])
            if len(unprocessed_files) > 10:
                shown += f" (+{len(unprocessed_files) - 10} autres)"
            details.append(
                f"Fichiers non traités ({len(unprocessed_files)}) : {shown}"
            )
        detail = "\n".join(details)

        self.status_message.emit(f"{title} ({state}). {message}", None)
        dialog_text = message + "\n" + detail
        if global_failure:
            QMessageBox.critical(self, f"{title} : {state}", dialog_text)
        elif summary.failed_count:
            QMessageBox.warning(
                self, f"{title} : {state} avec des échecs", dialog_text
            )
        elif (
            summary.operation == "export_gps"
            and export_file is not None
            and state == "terminée"
        ):
            self._show_gps_export_success_dialog(
                Path(export_file), f"{title} : {state}", dialog_text
            )
        else:
            QMessageBox.information(self, f"{title} : {state}", dialog_text)
        if summary.operation == "export_gps":
            if export_file is not None:
                report = self._session.report
                if report is not None:
                    self._gps_export_source = Path(report.source_path)
                self._gps_export_config = self._session.config
                self._existing_gps_export = Path(export_file)
                self._gps_export_status_loaded = True
                self._apply_gps_export_indicator()
            elif not cancelled:
                self.refresh_gps_export_indicator(force=True)
        if summary.operation in ("strip_gps", "strip_all") and (
            summary.processed_count > 0 or summary.failed_count > 0
        ):
            self.analysis_invalidated.emit()