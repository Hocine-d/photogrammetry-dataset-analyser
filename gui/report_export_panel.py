"""Bloc Exports en lecture seule — panneau d'export des rapports."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
)

from gui.session import Session
from gui.ui_helpers import accent, set_neutral_checkbox_style
from gui.worker_runner import WorkerCoordinator, WorkerTask
from gui.workflow_state import WorkflowUiState
from services import report_generator

_EXPORT_TOOLTIP = (
    "Exporter un rapport HTML autonome, détaillé et instantané du dataset "
    "(état du tri au moment de l'export, sans déplacement des photographies). "
    "Les coordonnées GPS sont exclues."
)
_EXPORT_TOOLTIP_PREPARED = (
    "Exporter un rapport HTML autonome et détaillé du dataset. "
    "Les coordonnées GPS sont exclues."
)
_INVENTORY_TOOLTIP = (
    "Ajoute un inventaire CSV d'une ligne par photographie (tableau à 28 colonnes), "
    "sans coordonnées GPS."
)
_JSON_TOOLTIP = (
    "Ajoute un export JSON structuré de tout le dataset, destiné aux traitements "
    "automatisés, sans coordonnées GPS."
)


class ReportExportPanel(QGroupBox):
    """Panneau de l'espace 4 « Rapports et édition métadonnées » : sélection du dossier et export HTML/JSON/CSV."""

    status_message = Signal(str, object)

    def __init__(
        self,
        session: Session,
        coordinator: WorkerCoordinator,
        parent=None,
    ) -> None:
        super().__init__("Rapport d'analyse (HTML / JSON / CSV)", parent)
        self._session = session
        self._coordinator = coordinator
        self._preparation_applied = False
        self.hide()

        layout = QGridLayout(self)
        # Interlignes : 2 px de base + 8 px de marge haute virtuelle sur les deux
        # lignes de cases (hauteur minimale 28 px, cases alignées en bas) = 10 px
        # entre le dossier et la 1re case puis entre les deux cases ; l'écart
        # avant le bouton est de 2 px et la marge basse de la grille est réduite
        # de 4 px en fin d'initialisation, donc la hauteur du panneau est stable.
        layout.setVerticalSpacing(2)
        self.output_dir_edit = QLineEdit()
        self.output_dir_edit.setPlaceholderText(
            "Dossier d'export (défaut : <source>/_prep/reports/)"
        )
        browse = QPushButton("Choisir…")
        browse.clicked.connect(self._browse_output_dir)

        layout.addWidget(QLabel("Dossier d'export :"), 0, 0)
        layout.addWidget(self.output_dir_edit, 0, 1)
        layout.addWidget(browse, 0, 2)

        self.inventory_checkbox = QCheckBox(
            "Inclure l'inventaire tabulaire détaillé (.csv)"
        )
        self.inventory_checkbox.setToolTip(_INVENTORY_TOOLTIP)
        set_neutral_checkbox_style(
            self.inventory_checkbox, "reportInventoryCheckbox"
        )
        self.inventory_checkbox.setChecked(False)
        layout.setRowMinimumHeight(1, 28)
        layout.addWidget(self.inventory_checkbox, 1, 0, 1, 2, Qt.AlignBottom)

        self.json_checkbox = QCheckBox(
            "Inclure l'export des données structurées JSON (.json)"
        )
        self.json_checkbox.setToolTip(_JSON_TOOLTIP)
        set_neutral_checkbox_style(self.json_checkbox, "reportJsonCheckbox")
        self.json_checkbox.setChecked(False)
        layout.setRowMinimumHeight(2, 28)
        layout.addWidget(self.json_checkbox, 2, 0, 1, 2, Qt.AlignBottom)

        self.stale_warning_label = QLabel("")
        self.stale_warning_label.setObjectName("reportStaleWarning")
        self.stale_warning_label.setWordWrap(True)
        self.stale_warning_label.setStyleSheet(
            "QLabel#reportStaleWarning { color: #f0b429; background: transparent; }"
        )
        self.stale_warning_label.hide()
        layout.addWidget(self.stale_warning_label, 3, 0, 1, 3)

        self.export_button = accent(QPushButton("Exporter le rapport"))
        self.export_button.setToolTip(_EXPORT_TOOLTIP)
        self.export_button.clicked.connect(self._export_report)
        layout.addWidget(self.export_button, 4, 2)

        # Compense les +2 px des deux lignes de cases (4 px au total) en
        # réduisant d'autant la marge basse de la grille : le panneau garde
        # exactement sa hauteur.
        margins = layout.contentsMargins()
        layout.setContentsMargins(
            margins.left(),
            margins.top(),
            margins.right(),
            max(0, margins.bottom() - 4),
        )

    def _resolve_default_output_dir(self, source: Path) -> Path:
        raw = "_prep/reports"
        report_conf = self._session.config.get("report", {})
        if hasattr(report_conf, "get"):
            candidate = report_conf.get("default_output_dir", raw)
            if isinstance(candidate, str) and candidate.strip():
                raw = candidate.strip()
        target = Path(raw)
        if target.is_absolute():
            return target
        return Path(source) / target

    def set_default_output_dir(self, source: Path) -> None:
        """Pré-remplit ``<source>/<report.default_output_dir>`` (défaut ``_prep/reports``)."""
        self.output_dir_edit.setText(str(self._resolve_default_output_dir(Path(source))))

    def refresh_enabled(self, busy_task: WorkerTask | None = None) -> None:
        """Active/désactive l'export selon le rapport et la tâche en cours."""
        task = busy_task if busy_task is not None else self._coordinator.active_task
        if self._session.report is None:
            enabled = False
            tooltip = "Aucune analyse disponible : lancez d'abord une analyse."
        elif task is not WorkerTask.IDLE or self._coordinator.is_busy:
            enabled = False
            tooltip = (
                "Une opération est en cours : attendez sa fin avant d'exporter."
            )
        else:
            enabled = True
            tooltip = ""
        self._set_export_enabled(enabled, tooltip)

    def apply_workflow_state(self, state: WorkflowUiState) -> None:
        self._preparation_applied = bool(state.prepared)
        self._set_export_enabled(state.exports_enabled, state.exports_tooltip)
        if state.export_stale_warning:
            self.stale_warning_label.setText(state.export_stale_warning)
            self.stale_warning_label.show()
        else:
            self.stale_warning_label.clear()
            self.stale_warning_label.hide()

    def _export_tooltip(self) -> str:
        if self._preparation_applied:
            return _EXPORT_TOOLTIP_PREPARED
        return _EXPORT_TOOLTIP

    def _set_export_enabled(self, enabled: bool, tooltip: str) -> None:
        self.export_button.setEnabled(bool(enabled))
        self.export_button.setToolTip(self._export_tooltip() if enabled else tooltip)

    def reset(self) -> None:
        """Vide le chemin d'export et masque le panneau."""
        self._preparation_applied = False
        self.output_dir_edit.clear()
        self.stale_warning_label.clear()
        self.stale_warning_label.hide()
        self.hide()

    def _browse_output_dir(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Dossier d'export des rapports")
        if folder:
            self.output_dir_edit.setText(folder)

    def _build_export_confirmation_text(
        self, output_dir: Path, include_inventory: bool, include_json: bool
    ) -> str:
        lines = [
            "Confirmer l'export du rapport d'analyse ?",
            "",
            "Dossier de destination :",
            str(output_dir),
            "",
            "Fichiers qui seront créés (horodatés à la seconde, format "
            "AAAA-MM-JJ_HHhMMmSSs) :",
            "",
            "• report_<dataset>_<horodatage>.html",
        ]
        if include_json:
            lines.append("• report_<dataset>_<horodatage>.json")
        else:
            lines.append("• Export JSON : non inclus (case décochée)")
        if include_inventory:
            lines.append("• inventaire_<dataset>_<horodatage>.csv")
        else:
            lines.append("• Inventaire CSV : non inclus (case décochée)")
        lines.extend(
            (
                "",
                "Les coordonnées GPS sont exclues. Les exports précédents à "
                "d'autres horodatages ne sont pas supprimés.",
                "",
                "Voulez-vous continuer ?",
            )
        )
        return "\n".join(lines)

    def _show_export_success_dialog(
        self, html_path: Path, result: report_generator.ExportResult
    ) -> None:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle("Rapport exporté")
        box.setTextFormat(Qt.PlainText)
        lines = [
            "Un rapport au format HTML a été créé et exporté vers :",
            str(html_path),
        ]
        bullets: list[str] = []
        if result.json_file is not None:
            bullets.append(
                "• Un export JSON a également été créé : "
                + Path(result.json_file).name
            )
        if result.inventory_file:
            bullets.append(
                "• Un inventaire .csv a été inclus : "
                + Path(result.inventory_file).name
            )
        if bullets:
            lines.append("")
            lines.extend(bullets)
        box.setText("\n".join(lines))
        ok_button = box.addButton("OK", QMessageBox.ButtonRole.AcceptRole)
        open_button = box.addButton(
            "Ouvrir le dossier", QMessageBox.ButtonRole.ActionRole
        )
        box.setDefaultButton(ok_button)
        box.exec()
        if box.clickedButton() is open_button:
            folder = html_path.parent
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                self.status_message.emit(
                    "Impossible d'ouvrir le dossier d'export : " + str(folder),
                    None,
                )

    def _export_report(self) -> None:
        if self._session.report is None or self._coordinator.is_busy:
            return
        default_dir = self._resolve_default_output_dir(
            Path(self._session.report.source_path)
        )
        output_dir = Path(self.output_dir_edit.text().strip() or default_dir)
        if output_dir.exists() and not output_dir.is_dir():
            QMessageBox.warning(
                self,
                "Export impossible",
                f"Le chemin cible n'est pas un dossier : {output_dir}",
            )
            return
        include_inventory = self.inventory_checkbox.isChecked()
        include_json = self.json_checkbox.isChecked()
        answer = QMessageBox.question(
            self,
            "Exporter le rapport",
            self._build_export_confirmation_text(
                output_dir, include_inventory, include_json
            ),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if answer != QMessageBox.Yes:
            return
        statuses = {}
        if self._session.store is not None:
            for path, status in self._session.store.snapshot().items():
                statuses[path] = status.value
        try:
            result = report_generator.export_bundle(
                self._session.report,
                statuses,
                output_dir,
                self._session.config,
                include_inventory=include_inventory,
                include_json=include_json,
                preparation_applied=self._preparation_applied,
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Export impossible", str(exc))
            return
        html_path = Path(result.html_file).resolve()
        self.status_message.emit("Rapport exporté : " + str(html_path), None)
        self._show_export_success_dialog(html_path, result)