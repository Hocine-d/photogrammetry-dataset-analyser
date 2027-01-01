"""Fenêtre principale : orchestrateur du parcours en quatre espaces de travail.

Les opérations longues passent par un unique thread worker via
``WorkerCoordinator`` ; le scan du dossier, l'export et la configuration restent
sur le thread principal, tandis que le précontrôle lourd de préparation est
exécuté par le worker unique. Chaque espace visuel est porté par un panneau
dédié câblé dans ``_connect_panels``.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from html import escape as html_escape
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEvent, QObject, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from config import save_config
from core import dataset_scanner
from core.decisions import DecisionStore
from core.duplicates import EMPTY_DUPLICATE_PLAN, plan_duplicate_resolution
from gui import APP_STYLESHEET
from gui.duplicate_resolver import confirm_duplicate_plan
from gui.exif_panel import ExifPanel
from gui.metashape_panel import MetashapePanel
from gui.outputs_panel import OutputsPanel
from gui.preparation_errors import status_text_for_error
from gui.preparation_panel import PreparationPanel
from gui.progress_panel import ProgressPanel
from gui.report_export_panel import ReportExportPanel
from gui.results_panel import ResultsPanel
from gui.results_view import DashboardWidget
from gui.session import Session
from gui.settings_dialog import SettingsDialog
from gui.source_panel import SourcePanel
from gui.worker_runner import WorkerCoordinator, WorkerTask
from gui.workers import AnalysisWorker
from gui.workflow_nav import WorkflowNav
from gui.workflow_state import (
    PREPARATION_CANCELLED,
    PREPARATION_NONE,
    PREPARATION_PREPARED,
    PREPARATION_PREPARED_WITH_ANOMALIES,
    WorkflowUiState,
    build_workflow_ui_state,
)
from readers.exiftool_client import ExifToolClient

LOGGER = logging.getLogger(__name__)

# Hauteur minimale utilisable de l'espace Explorer & Trier : en dessous, un
# défilement vertical local prend le relais pour ne tronquer aucune vue.
# 540 px = chrome ResultsPanel resserré (142 px) + minimum Frise (398 px).
_EXPLORER_MIN_CONTENT_HEIGHT = 540

# Opérations EXIF qui figent toute l'entrée de la fenêtre, hors bouton
# « Annuler » de leur propre rangée de progression.
_EXIF_INPUT_LOCK_OPERATIONS: frozenset[str] = frozenset(
    {"export_gps", "strip_gps", "strip_all"}
)

# Événements d'entrée neutralisés par le filtre applicatif pendant ce verrou.
_BLOCKED_INPUT_EVENTS: frozenset[QEvent.Type] = frozenset(
    {
        QEvent.Type.MouseButtonPress,
        QEvent.Type.MouseButtonRelease,
        QEvent.Type.MouseButtonDblClick,
        QEvent.Type.MouseMove,
        QEvent.Type.Wheel,
        QEvent.Type.ContextMenu,
        QEvent.Type.KeyPress,
        QEvent.Type.KeyRelease,
        QEvent.Type.ShortcutOverride,
        QEvent.Type.DragEnter,
        QEvent.Type.DragMove,
        QEvent.Type.DragLeave,
        QEvent.Type.Drop,
        QEvent.Type.TouchBegin,
        QEvent.Type.TouchUpdate,
        QEvent.Type.TouchEnd,
        QEvent.Type.TouchCancel,
    }
)


class MainWindow(QMainWindow):
    """Fenêtre principale de Photogrammetry Dataset Analyser."""

    def __init__(
        self,
        config: Mapping[str, Any],
        parent=None,
        *,
        exiftool_client: Any | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Photogrammetry Dataset Analyser")
        self.resize(1240, 860)
        self.setStyleSheet(APP_STYLESHEET)

        cfg = dict(config)
        client = (
            exiftool_client
            if exiftool_client is not None
            else ExifToolClient.from_config(cfg)
        )
        self.session = Session(config=cfg, exiftool_client=client)
        self.coordinator = WorkerCoordinator(self)
        self._pending_records: list = []
        self._header_dataset_path: Path | None = None
        self._preparation_status: str = PREPARATION_NONE
        self._prepared_keep_names: bool = False
        self._workflow_state: WorkflowUiState | None = None
        self._pending_space_after_analysis: int | None = None
        self._exif_input_locked = False
        self._exif_locked_widgets: tuple[tuple[QWidget, bool], ...] = ()

        self._build_ui()
        self._connect_panels()
        self.metashape_panel.detect()
        self._update_exiftool_banner()
        self._sync_workflow_ui()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        central = QWidget()
        self._layout = QVBoxLayout(central)
        self._layout.setContentsMargins(18, 14, 18, 14)
        self._layout.setSpacing(10)
        self.setCentralWidget(central)

        self.workflow_nav = WorkflowNav(self)
        self.header_dataset_label = self.workflow_nav.dataset_label
        self.header_dataset_label.setSizePolicy(
            QSizePolicy.Maximum, QSizePolicy.Preferred
        )
        self.header_dataset_label.clicked.connect(self._open_header_dataset)
        self.stepper = self.workflow_nav
        self.stepper_buttons = self.workflow_nav.step_buttons
        self.dataset_state_label = self.workflow_nav.dataset_state_label
        self.open_dataset_button = self.workflow_nav.open_dataset_button
        self._layout.addWidget(self.workflow_nav)

        self._banner_container = QWidget()
        banner_row = QHBoxLayout(self._banner_container)
        banner_row.setContentsMargins(0, 0, 0, 0)
        banner_row.setSpacing(8)
        self._banner_label = QLabel()
        self._banner_label.setObjectName("banner")
        self._banner_label.setWordWrap(True)
        self._banner_label.hide()
        banner_row.addWidget(self._banner_label, 1)
        self.relaunch_analysis_button = QPushButton("Relancer l'analyse")
        self.relaunch_analysis_button.hide()
        self.relaunch_analysis_button.clicked.connect(
            self._relaunch_analysis_from_banner
        )
        banner_row.addWidget(self.relaunch_analysis_button)
        self._banner_container.hide()
        self._layout.addWidget(self._banner_container)

        self.source_panel = SourcePanel(
            self.session,
            self.coordinator,
            self,
            metashape_available_provider=lambda: (
                self.metashape_panel._executable is not None
            ),
        )
        self.progress_panel = ProgressPanel(self)
        self.results_panel = ResultsPanel(self.session, self.coordinator, self)
        self.preparation_panel = PreparationPanel(self.session, self.coordinator, self)
        self.report_panel = ReportExportPanel(self.session, self.coordinator, self)
        self.metashape_panel = MetashapePanel(
            self.session,
            self.coordinator,
            self,
            dataset_name_provider=self.preparation_panel.dataset_name,
        )
        self.exif_panel = ExifPanel(self.session, self.coordinator, self)

        # Espace 0 — Analyse et vue globale (progression et tableau de bord intégrés).
        self.source_space = QWidget()
        source_layout = QVBoxLayout(self.source_space)
        source_layout.setContentsMargins(0, 0, 0, 0)
        source_layout.setSpacing(10)
        source_layout.addWidget(self.source_panel)
        source_layout.addWidget(self.progress_panel)
        self.dashboard = DashboardWidget(self.source_space)
        self.dashboard.hide()
        source_layout.addWidget(self.dashboard)
        source_layout.addStretch(1)

        # Espace 2 — Explorer & Trier : défilement vertical local autour de
        # tout le panneau (pas de scroll global). La barre horizontale est
        # désactivée pour conserver la contraction horizontale actuelle.
        self.explorer_space = QWidget()
        explorer_layout = QVBoxLayout(self.explorer_space)
        explorer_layout.setContentsMargins(0, 0, 0, 0)
        explorer_layout.setSpacing(0)
        self.explorer_scroll = QScrollArea(self.explorer_space)
        self.explorer_scroll.setObjectName("explorerScroll")
        self.explorer_scroll.setWidgetResizable(True)
        self.explorer_scroll.setFrameShape(QFrame.NoFrame)
        self.explorer_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.explorer_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.explorer_content = QWidget()
        explorer_content_layout = QVBoxLayout(self.explorer_content)
        explorer_content_layout.setContentsMargins(0, 0, 0, 0)
        explorer_content_layout.setSpacing(0)
        self.results_panel.setMinimumHeight(_EXPLORER_MIN_CONTENT_HEIGHT)
        explorer_content_layout.addWidget(self.results_panel, 1)
        self.explorer_scroll.setWidget(self.explorer_content)
        explorer_layout.addWidget(self.explorer_scroll, 1)

        # Espace 3 — Appliquer les rejets et renommer, puis ouvrir dans Metashape.
        # Défilement local (pas de scroll global) : le contenu garde sa hauteur
        # naturelle au lieu d'être comprimé quand la fenêtre est basse, ce qui
        # évite le chevauchement aide/bilan après préparation.
        self.preparation_space = QWidget()
        preparation_layout = QVBoxLayout(self.preparation_space)
        preparation_layout.setContentsMargins(0, 0, 0, 0)
        preparation_layout.setSpacing(0)
        self.preparation_scroll = QScrollArea(self.preparation_space)
        self.preparation_scroll.setObjectName("preparationScroll")
        self.preparation_scroll.setWidgetResizable(True)
        self.preparation_scroll.setFrameShape(QFrame.NoFrame)
        self.preparation_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.preparation_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.preparation_content = QWidget()
        preparation_content_layout = QVBoxLayout(self.preparation_content)
        preparation_content_layout.setContentsMargins(0, 0, 0, 0)
        # Espace sombre entre PreparationPanel et MetashapePanel : 10 px + 30 %.
        preparation_content_layout.setSpacing(13)
        preparation_content_layout.addWidget(self.preparation_panel)
        preparation_content_layout.addWidget(self.metashape_panel)
        preparation_content_layout.addStretch(1)
        self.preparation_scroll.setWidget(self.preparation_content)
        preparation_layout.addWidget(self.preparation_scroll, 1)

        # Espace 4 — Rapports et édition métadonnées (2 blocs : Exports / EXIF).
        self.outputs_panel = OutputsPanel(
            self.report_panel,
            self.exif_panel,
            self,
        )

        self.space_stack = QStackedWidget()
        self.space_stack.addWidget(self.source_space)
        self.space_stack.addWidget(self.explorer_space)
        self.space_stack.addWidget(self.preparation_space)
        self.space_stack.addWidget(self.outputs_panel)
        self.space_stack.setCurrentIndex(0)
        self.stack = self.space_stack
        # Les espaces se contraignent à la fenêtre (pas de scroll global) ;
        # seuls les contenus longs (sorties, listes) défilent localement.
        self.workflow_nav.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.space_stack.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        for page in (
            self.source_space,
            self.explorer_space,
            self.preparation_space,
            self.outputs_panel,
        ):
            page.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.results_panel.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        self._layout.addWidget(self.space_stack, 1)

        self.status_summary_label = QLabel()
        self.status_summary_label.setTextFormat(Qt.RichText)
        self.status_message_label = QLabel("Prêt.")
        self.status_message_label.setTextFormat(Qt.PlainText)
        self.status_message_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.status_message_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.status_message_label.setToolTip("Prêt.")
        self.statusBar().addWidget(self.status_summary_label)
        self.statusBar().addPermanentWidget(self.status_message_label, 1)

    def go_to_space(self, index: int) -> None:
        """Affiche l'espace demandé s'il est accessible selon l'état du parcours."""
        if self._exif_input_locked:
            return
        if not 0 <= index < self.space_stack.count():
            return
        if not self.workflow_nav.step_buttons[index].isEnabled():
            return
        self.space_stack.setCurrentIndex(index)
        self.workflow_nav.set_current_space(index)
        if self._workflow_state is not None:
            self.workflow_nav.apply_workflow_state(
                self._workflow_state,
                dataset_available=self._header_dataset_path is not None,
            )

    def _go_to_space(self, index: int) -> None:
        self.go_to_space(index)

    def _on_dashboard_group_requested(
        self, kind: str, key: object, label: str
    ) -> None:
        """Route un clic du tableau de bord global vers Explorer & Trier."""
        if self.session.report is None:
            return
        self.results_panel.apply_global_group_filter(kind, key, label)
        self.go_to_space(1)

    @property
    def current_space(self) -> int:
        return int(self.space_stack.currentIndex())

    def _connect_panels(self) -> None:
        self.coordinator.busy_changed.connect(self._on_worker_busy_changed)
        self.coordinator.thread_finished.connect(self._on_worker_thread_finished)
        self.coordinator.error_reported.connect(self._on_worker_error_reported)
        self.coordinator.cancel_announced.connect(
            lambda: self._set_status_message("Annulation demandée…")
        )
        self.coordinator.start_failed.connect(
            lambda msg: QMessageBox.critical(self, "Erreur interne", msg)
        )

        self.workflow_nav.space_requested.connect(self.go_to_space)
        self.workflow_nav.settings_requested.connect(self._open_settings)
        self.workflow_nav.open_dataset_requested.connect(self._open_header_dataset)
        self.dashboard.group_requested.connect(self._on_dashboard_group_requested)

        self.source_panel.analysis_requested.connect(self._start_analysis)
        self.source_panel.settings_requested.connect(self._open_settings)
        self.source_panel.open_psx_requested.connect(self._open_psx_from_source)
        self.source_panel.preparation_resume_requested.connect(
            self._resume_preparation_from_source
        )
        self.progress_panel.cancel_requested.connect(self.coordinator.cancel)
        self.results_panel.status_summary_changed.connect(self._on_status_summary_changed)
        self.results_panel.status_message.connect(self._set_status_message)
        self.results_panel.prepare_dataset_requested.connect(lambda: self.go_to_space(2))

        self.preparation_panel.status_message.connect(self._set_status_message)
        self.preparation_panel.decision_controls_requested.connect(
            self.results_panel.set_decision_controls_enabled
        )
        self.preparation_panel.status_counts_refresh_requested.connect(
            self.results_panel.refresh_status_counts
        )
        self.preparation_panel.preparation_summary_ready.connect(
            self.results_panel.apply_preparation_summary
        )
        self.preparation_panel.preparation_completed.connect(
            self._on_preparation_completed
        )
        self.preparation_panel.precheck_flow_finished.connect(self._sync_workflow_ui)

        self.report_panel.status_message.connect(self._set_status_message)
        self.metashape_panel.status_message.connect(self._set_status_message)
        self.metashape_panel.progress_text.connect(self._set_status_message)
        self.exif_panel.status_message.connect(self._set_status_message)
        self.exif_panel.analysis_invalidated.connect(self._mark_analysis_stale)

    # ------------------------------------------------------- en-tête & statut
    def _set_status_message(self, message: str, tooltip: str | None = None) -> None:
        first_line = message.splitlines()[0] if message else ""
        self.status_message_label.setText(first_line)
        self.status_message_label.setToolTip(
            html_escape(tooltip if tooltip is not None else message, quote=False)
        )

    def _clear_header_dataset(self) -> None:
        self._header_dataset_path = None
        self.header_dataset_label.clear()
        self.header_dataset_label.setToolTip("")
        self.header_dataset_label.hide()
        self.workflow_nav.set_dataset_available(False)

    @staticmethod
    def _header_dataset_name(source: Path) -> str:
        path = Path(source)
        try:
            return path.name or path.resolve().name or str(path)
        except OSError:
            return path.name or str(path)

    def _show_header_dataset(self, source: Path) -> None:
        self._header_dataset_path = Path(source)
        name = self._header_dataset_name(source)
        text = f"- {name}"
        self.workflow_nav.set_dataset_available(True)
        self.header_dataset_label.setToolTip(
            html_escape(f"Nom du dossier sur le disque {source}", quote=False)
        )
        self.header_dataset_label.setText(
            self.header_dataset_label.fontMetrics().elidedText(
                text, Qt.ElideMiddle, 500
            )
        )
        self.header_dataset_label.show()

    def _open_header_dataset(self) -> None:
        path = self._header_dataset_path
        if path is None:
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self._set_status_message("Impossible d'ouvrir le dossier : " + str(path))

    @staticmethod
    def _same_folder(first: Path, second: Path) -> bool:
        try:
            return Path(first).resolve() == Path(second).resolve()
        except OSError:
            return Path(first) == Path(second)

    def _open_psx_from_source(self, psx_path: Path) -> None:
        """Ouvre directement un projet ``.psx`` détecté dans l'espace Source."""
        path = Path(psx_path)
        if self.coordinator.is_busy:
            self._set_status_message(
                "Une opération est en cours : attendez sa fin avant d'ouvrir Metashape."
            )
            return
        if not path.is_file():
            self._set_status_message("Projet Metashape introuvable : " + str(path))
            self.source_panel.update_candidate_count()
            return
        self.metashape_panel.open_project_direct(path)

    def _resume_preparation_from_source(self, folder: Path) -> None:
        """Raccourci de reprise de préparation depuis l'écran Source.

        Avec un rapport correspondant au dossier, ouvre l'espace Préparer sans
        relancer d'analyse. Sinon, lance l'analyse réelle du dossier (jamais de
        rapport fabriqué) puis bascule sur l'espace Préparer à sa fin.
        """
        if self.coordinator.is_busy:
            self._set_status_message(
                "Une opération est en cours : attendez sa fin avant de reprendre la "
                "préparation."
            )
            return
        target = Path(folder)
        report = self.session.report
        if report is not None and self._same_folder(Path(report.source_path), target):
            self.go_to_space(2)
            if (
                self._workflow_state is not None
                and self._workflow_state.is_prepared
            ):
                self._set_status_message(
                    "Préparation déjà effectuée : le bilan reste consultable ci-dessous."
                )
            elif self.session.analysis_stale:
                self._set_status_message(
                    "Analyse obsolète : relancez l'analyse avant de reprendre la "
                    "préparation."
                )
            else:
                self._set_status_message(
                    "Préparation existante détectée : lancez la préparation pour "
                    "reprendre ou archiver."
                )
            return
        self._start_analysis(target, after_analysis_space=2)

    def _show_banner(self, text: str, *, relaunch: bool = False) -> None:
        self._banner_label.setText(text)
        self._banner_label.show()
        self._banner_container.show()
        if relaunch:
            self.relaunch_analysis_button.show()
        else:
            self.relaunch_analysis_button.hide()

    def _hide_banner(self) -> None:
        self._banner_label.hide()
        self.relaunch_analysis_button.hide()
        self._banner_container.hide()

    def _update_exiftool_banner(self) -> None:
        if self.session.exiftool_client.available:
            self._hide_banner()
        else:
            self._show_banner(
                "ExifTool est absent ou non fonctionnel : analyse EXIF en mode limité "
                "(signalement exif_analysis_incomplete).",
                relaunch=False,
            )

    def _mark_analysis_stale(self) -> None:
        self.session.analysis_stale = True
        self._show_banner(
            "Les fichiers ont été modifiés : l'analyse est obsolète, relancez-la "
            "avant toute préparation.",
            relaunch=True,
        )
        self.source_panel.refresh_analyze_button()
        self._sync_workflow_ui()

    def _relaunch_analysis_from_banner(self) -> None:
        if self.coordinator.is_busy:
            return
        report = self.session.report
        if report is not None:
            self._start_analysis(Path(report.source_path))
            return
        self._start_analysis()

    # ------------------------------------------------------- réactions inter-panneaux
    def _exif_lock_targets(self) -> tuple[QWidget, ...]:
        """Zones interactives figées pendant une opération EXIF verrouillée."""
        exif_panel = self.exif_panel
        return (
            self.workflow_nav,
            self._banner_container,
            self.source_panel,
            self.progress_panel,
            self.dashboard,
            self.results_panel,
            self.preparation_panel,
            self.metashape_panel,
            self.report_panel,
            exif_panel.exif_safe_section,
            exif_panel.exif_danger_section,
            exif_panel.exif_alert_label,
            self.explorer_scroll.verticalScrollBar(),
            self.preparation_scroll.verticalScrollBar(),
            self.outputs_panel.scroll_area.verticalScrollBar(),
        )

    def _is_exif_cancel_target(self, watched: object) -> bool:
        if not isinstance(watched, QWidget):
            return False
        cancel = self.exif_panel.exif_cancel_button
        return watched is cancel or cancel.isAncestorOf(watched)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        """Bloque toute entrée pendant une opération EXIF, sauf « Annuler ».

        Les événements natifs ciblant un ``QWindow`` sont laissés passer pour
        que Qt les traduise vers le widget réel : le filtre décide ensuite sur
        l'événement du widget (``exif_cancel_button`` autorisé, le reste bloqué).
        """
        if (
            self._exif_input_locked
            and isinstance(watched, QWidget)
            and event is not None
            and event.type() in _BLOCKED_INPUT_EVENTS
            and not self._is_exif_cancel_target(watched)
        ):
            return True
        return super().eventFilter(watched, event)

    def _set_exif_input_lock(self, locked: bool) -> None:
        """Fige l'entrée de la fenêtre pendant une opération EXIF verrouillée.

        Les panneaux et la navigation sont désactivés visuellement, un filtre
        d'événements applicatif couvre les widgets restants et le bouton
        « Annuler » de la rangée EXIF reste seul cliquable.
        """
        locked = bool(locked)
        if locked == self._exif_input_locked:
            return
        app = QApplication.instance()
        if locked:
            self._exif_input_locked = True
            self._exif_locked_widgets = tuple(
                (widget, widget.isEnabled()) for widget in self._exif_lock_targets()
            )
            for widget, _was_enabled in self._exif_locked_widgets:
                widget.setEnabled(False)
            if app is not None:
                app.installEventFilter(self)
            self.exif_panel.exif_cancel_button.setFocus(
                Qt.FocusReason.OtherFocusReason
            )
            return
        self._exif_input_locked = False
        if app is not None:
            app.removeEventFilter(self)
        for widget, was_enabled in self._exif_locked_widgets:
            widget.setEnabled(was_enabled)
        self._exif_locked_widgets = ()

    def _exif_input_lock_required(self, task: WorkerTask | None = None) -> bool:
        effective = task if task is not None else self.coordinator.active_task
        return (
            effective is WorkerTask.EXIF
            and self.coordinator.exif_operation in _EXIF_INPUT_LOCK_OPERATIONS
            and self.coordinator.is_busy
        )

    def _sync_workflow_ui(self, task: WorkerTask | None = None) -> None:
        """Dérive ``WorkflowUiState`` et l'applique à tous les panneaux.

        ``task`` propage la phase annoncée par ``busy_changed`` ; sans argument,
        la tâche active du coordinateur fait foi. Les rescans du dossier source
        (``scan_dataset`` / ``SourcePanel.update_candidate_count()``) sont
        déclenchés par la saisie du dossier, la validation des paramètres, la
        fin de préparation, chaque lancement d'analyse, l'annulation d'analyse,
        l'échec de démarrage d'un worker, le rejet d'un rapport partiel ou
        l'ouverture d'un ``.psx`` introuvable. La synchronisation relit en
        revanche les artefacts via ``MetashapePanel.refresh_buttons()`` et la
        pastille d'export GPS.
        """
        effective_task = task if task is not None else self.coordinator.active_task
        if (
            effective_task is WorkerTask.IDLE
            and self.preparation_panel.in_precheck_flow
        ):
            # Pas de trou IDLE entre le précontrôle et l'exécution qui le suit.
            effective_task = WorkerTask.PREPARATION
        active_name = (
            effective_task.name
            if isinstance(effective_task, WorkerTask)
            else str(effective_task)
        )
        state = build_workflow_ui_state(
            has_report=self.session.report is not None,
            preparation_status=self._preparation_status,
            analysis_stale=self.session.analysis_stale,
            active_task_name=active_name,
            can_cancel=self.coordinator.can_cancel,
            prepared_keep_names=self._prepared_keep_names,
            is_thread_running=self.coordinator.is_thread_running(),
        )
        self._workflow_state = state
        busy = bool(state.worker_active)
        self.relaunch_analysis_button.setEnabled(not busy)
        self.relaunch_analysis_button.setToolTip(
            "Une opération est en cours : attendez sa fin avant de relancer l'analyse."
            if busy
            else ""
        )
        self.source_panel.apply_workflow_state(state)
        self.source_panel.refresh_enabled(busy_task=effective_task)
        self.preparation_panel.apply_workflow_state(state)
        self.preparation_panel.refresh_enabled(busy_task=effective_task)
        self.results_panel.apply_workflow_state(state)
        self.report_panel.apply_workflow_state(state)
        self.exif_panel.apply_workflow_state(state)
        self.metashape_panel.apply_workflow_state(state)
        self.metashape_panel.refresh_buttons(busy_task=effective_task)
        if hasattr(self, "workflow_nav"):
            self.workflow_nav.apply_workflow_state(
                state,
                dataset_available=self._header_dataset_path is not None,
            )
            if hasattr(self, "space_stack"):
                current = self.space_stack.currentIndex()
                if not self.workflow_nav.step_buttons[current].isEnabled():
                    self.go_to_space(0)
        self._set_exif_input_lock(self._exif_input_lock_required(effective_task))

    def _on_worker_busy_changed(self, task: WorkerTask) -> None:
        self.progress_panel.cancel_button.setEnabled(
            task is not WorkerTask.IDLE and self.coordinator.can_cancel
        )
        self._sync_workflow_ui(task)

    def _on_worker_thread_finished(self) -> None:
        """Resynchronise l'UI quand le QThread a réellement cessé de tourner."""
        self._sync_workflow_ui()

    def _on_worker_error_reported(self, message: str, _fatal: bool) -> None:
        self._set_status_message(status_text_for_error(message), tooltip=message)

    def _on_status_summary_changed(self, html_text: str) -> None:
        self.status_summary_label.setText(html_text)
        self.preparation_panel.refresh_enabled()

    def _on_preparation_completed(self, summary, cancelled: bool) -> None:
        if cancelled:
            self._preparation_status = PREPARATION_CANCELLED
            self._prepared_keep_names = False
        else:
            failed = int(getattr(summary, "failed_count", 0) or 0)
            anomalies = (
                summary.anomaly_operations()
                if summary is not None and hasattr(summary, "anomaly_operations")
                else ()
            )
            if failed > 0 or anomalies:
                self._preparation_status = PREPARATION_PREPARED_WITH_ANOMALIES
            else:
                self._preparation_status = PREPARATION_PREPARED
            self._prepared_keep_names = bool(
                self.preparation_panel.keep_names_checkbox.isChecked()
            )
        # La préparation a pu déplacer/renommer des fichiers à la racine : seul
        # moment où un rescan disque est justifié à la sortie d'un worker.
        self.source_panel.update_candidate_count()
        if not cancelled:
            self.report_panel.show()
            self.metashape_panel.show()
            self.exif_panel.show()
            self.exif_panel.refresh_gps_export_indicator(force=True)
        self._sync_workflow_ui()

    # ------------------------------------------------------- cycle d'analyse
    def _reset_duplicate_state(self) -> None:
        self.session.duplicates = EMPTY_DUPLICATE_PLAN
        self.results_panel.reset_duplicate_filters()

    def _reset_analysis_state(self) -> None:
        self._clear_header_dataset()
        self.metashape_panel.reset()
        if self.session.analysis_stale:
            self._hide_banner()
        else:
            self.relaunch_analysis_button.hide()
        self._preparation_status = PREPARATION_NONE
        self._prepared_keep_names = False
        self._pending_space_after_analysis = None
        self.session.analysis_stale = False
        self._reset_duplicate_state()
        self.session.report = None
        self.session.store = None
        self._pending_records.clear()
        self.session.photos_by_path = {}
        self.results_panel.reset()
        self.explorer_scroll.verticalScrollBar().setValue(0)
        self.preparation_scroll.verticalScrollBar().setValue(0)
        self.dashboard.clear()
        self.dashboard.hide()
        self.status_summary_label.setText("")
        self.preparation_panel.reset()
        self.report_panel.reset()
        self.exif_panel.hide()
        self._sync_workflow_ui()

    def _start_analysis(
        self,
        folder: Path | None = None,
        *,
        after_analysis_space: int | None = None,
    ) -> None:
        if self.coordinator.is_busy:
            return
        if folder is None:
            raw = self.source_panel.folder_path_text()
            if not raw:
                return
            folder = Path(raw)
        if not folder.is_dir():
            self.source_panel.set_missing_folder()
            QMessageBox.warning(self, "Analyse", "Le dossier sélectionné est introuvable.")
            return
        try:
            scan = dataset_scanner.scan_dataset(folder, self.session.config)
        except OSError as exc:
            QMessageBox.critical(
                self, "Analyse", f"Impossible de lire ce dossier : {exc.strerror or exc}"
            )
            return
        if not scan.candidates:
            QMessageBox.information(
                self, "Analyse",
                "Aucune image prise en charge n'a été trouvée dans ce dossier.",
            )
            return
        if not self.source_panel.confirm_restart_analysis(
            folder, downstream_open=not self.report_panel.isHidden()
        ):
            return
        try:
            worker = AnalysisWorker(
                self.session.config, folder, client=self.session.exiftool_client
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Analyse", f"Impossible de démarrer l'analyse : {exc}")
            return
        self.source_panel.stop_scan_timer()
        self.progress_panel.analysis_photo_count = len(scan.candidates)
        self._reset_analysis_state()
        self._pending_space_after_analysis = after_analysis_space
        self.go_to_space(0)
        self._update_exiftool_banner()
        self.progress_panel.begin(stage="")
        self.source_panel.set_analyze_enabled(False)
        self.source_panel.set_analysis_controls_enabled(False)
        self.source_panel.refresh_analyze_button()
        started = self.coordinator.start(
            WorkerTask.ANALYSIS,
            worker,
            self._analysis_finished,
            slots={
                "progress": self.progress_panel.set_analysis_progress,
                "stage_changed": self.progress_panel.set_stage,
                "file_processed": self._on_file_processed,
                "finding_created": lambda _finding: None,
                "cancelled": self._analysis_cancelled,
            },
        )
        if started is False:
            self._pending_space_after_analysis = None
            self.progress_panel.hide()
            self.source_panel.set_analysis_controls_enabled(True)
            self.source_panel.update_candidate_count()
            self._sync_workflow_ui()
            self._set_status_message(
                "Impossible de démarrer l'analyse : une opération est encore active."
            )

    def _on_file_processed(self, record) -> None:
        self._pending_records.append(record)

    def _flush_pending_records(self) -> None:
        if self._pending_records:
            self.results_panel.model.append_records(self._pending_records)
            self._pending_records.clear()

    def _analysis_cancelled(self) -> None:
        self.coordinator.finish(WorkerTask.ANALYSIS)
        self._pending_records.clear()
        self._pending_space_after_analysis = None
        self.progress_panel.hide()
        if self.coordinator.closing:
            return
        self.source_panel.update_candidate_count()
        if self.coordinator.fatal_error:
            QMessageBox.critical(self, "Analyse en échec", self.coordinator.fatal_error)

    def _analysis_finished(self, report) -> None:
        """Installe le rapport ; les doublons sont résolus avant le Profil et les filtres."""
        self.coordinator.finish(WorkerTask.ANALYSIS)
        self._pending_records.clear()
        self.progress_panel.hide()
        if self.coordinator.closing:
            return
        if report.is_partial:
            answer = QMessageBox.question(
                self, "Analyse annulée",
                "L'analyse a été annulée. Conserver le rapport partiel "
                "(données de lecture sans signalements) ?",
            )
            if answer != QMessageBox.Yes:
                self._reset_analysis_state()
                self._set_status_message("Analyse annulée : rapport partiel rejeté.")
                self.source_panel.update_candidate_count()
                return

        self._reset_duplicate_state()
        self._clear_header_dataset()
        self._preparation_status = PREPARATION_NONE
        self._prepared_keep_names = False
        self.session.report = report
        self.session.store = DecisionStore(report)
        self.session.photos_by_path = {p.relative_path: p for p in report.photos}
        self.results_panel.begin_report(report)
        self.dashboard.update_report(report)
        self.dashboard.show()
        self._show_header_dataset(report.source_path)
        plan = plan_duplicate_resolution(report)
        if plan.groups and confirm_duplicate_plan(self, plan):
            self.results_panel.apply_duplicate_plan(plan)
            if plan.resolved:
                self.session.duplicates = plan
        visible_photos = tuple(
            photo for photo in report.photos
            if photo.relative_path not in self.session.duplicates.rejected
        )
        self.results_panel.finish_report(report, visible_photos)
        self.explorer_scroll.verticalScrollBar().setValue(0)
        self.preparation_scroll.verticalScrollBar().setValue(0)
        self.preparation_panel.show()
        self.preparation_panel.set_dataset_name(report.default_dataset_name)
        self.report_panel.set_default_output_dir(report.source_path)
        self.report_panel.show()
        self.metashape_panel.show()
        self.exif_panel.show()
        self.source_panel.set_analyze_enabled(True)
        self.source_panel.refresh_analyze_button()
        target_space = self._pending_space_after_analysis
        self._pending_space_after_analysis = None
        message = (
            "Analyse terminée : " + str(report.summary.images_supported) + " photographies, "
            + str(len(report.findings)) + " signalement(s)."
        )
        if self.session.duplicates.resolved:
            message += f" {len(self.session.duplicates.keepers)} doublon(s) résolu(s)."
        if target_space == 2:
            message += (
                " Préparation existante détectée : lancez la préparation pour "
                "reprendre ou archiver."
            )
        self._set_status_message(message)
        self._sync_workflow_ui()
        if target_space == 2:
            self.go_to_space(2)
        else:
            self.go_to_space(0)

    # ------------------------------------------------------- paramètres & fermeture
    def _open_settings(self) -> None:
        dialog = SettingsDialog(self.session.config, self)
        if dialog.exec() == QDialog.Accepted:
            self.session.config = dialog.config()
            try:
                save_config(self.session.config)
            except Exception as exc:  # noqa: BLE001
                QMessageBox.warning(self, "Paramètres", "Enregistrement impossible : " + str(exc))
            # Les réglages ExifTool (timeouts, taille de lot) sont portés par
            # le client : on le recrée pour les appliquer sans redémarrage. Un
            # Worker déjà lancé garde l'ancien client jusqu'à sa fin.
            self.session.exiftool_client = ExifToolClient.from_config(self.session.config)
            if not self.session.analysis_stale:
                self._update_exiftool_banner()
            self.source_panel.update_candidate_count()
            self.metashape_panel.detect()
            self.source_panel.refresh_enabled()
            self.metashape_panel.refresh_buttons()
            self.metashape_panel.on_metashape_settings_changed()
            self.results_panel.refresh_status_counts()

    def closeEvent(self, event) -> None:
        """Fermeture refusée tant qu'un worker ne peut pas être arrêté."""
        self._set_exif_input_lock(False)
        self.coordinator.begin_closing()
        if not self.coordinator.cleanup():
            self.coordinator.abort_closing()
            QMessageBox.information(
                self, "Opération en cours",
                "Une opération est encore en cours et ne peut pas être interrompue "
                "immédiatement (par exemple Metashape). Attendez sa fin avant de fermer.",
            )
            self._sync_workflow_ui()
            event.ignore()
            return
        self.metashape_panel.stop_poll()
        self.source_panel.stop_scan_timer()
        super().closeEvent(event)