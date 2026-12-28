"""Espace Analyse et vue globale — sélection du dossier dataset et paramètres."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import ClassVar

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
)

from core import dataset_scanner
from gui.session import Session
from gui.source_artifacts import (
    PsxProject,
    SourceArtifacts,
    detect_source_artifacts,
)
from gui.ui_helpers import accent, enlarge_primary, set_button_accent
from gui.worker_runner import WorkerCoordinator, WorkerTask
from gui.workflow_state import WorkflowUiState


class SourcePanel(QGroupBox):
    """Panneau de l'espace 1 « Analyse et vue globale » : choix du dossier, comptage candidat, lancement."""

    _ANALYZE_BUTTON_DEFAULT = "Analyser"
    _ANALYZE_BUTTON_REANALYZE = "Relancer l'analyse…"
    _ANALYZE_BUTTON_STALE = "Relancer l'analyse"
    _BUSY_CONTROL_REASONS: ClassVar[dict[WorkerTask, str]] = {
        WorkerTask.ANALYSIS: "Analyse en cours : le dossier source est verrouillé.",
        WorkerTask.PREPARATION: "Préparation en cours : le dossier source est verrouillé.",
        WorkerTask.METASHAPE: "Opération Metashape en cours : le dossier source est verrouillé.",
        WorkerTask.EXIF: "Opération EXIF en cours : le dossier source est verrouillé.",
    }
    _DEFAULT_BUSY_CONTROL_REASON = (
        "Une opération est en cours : le dossier source est verrouillé."
    )
    _BUSY_ANALYZE_TOOLTIP = (
        "Une opération est en cours : attendez sa fin avant de lancer une analyse."
    )
    _BUSY_ARTIFACT_TOOLTIP = (
        "Une opération est en cours : attendez sa fin avant d'utiliser les raccourcis."
    )
    _NO_METASHAPE_TOOLTIP = (
        "Metashape n'est pas détecté sur cet appareil : installez-le ou "
        "renseignez son chemin dans Paramètres…."
    )
    _PSX_SUMMARY_MAX_NAMES = 2

    analysis_requested = Signal(Path)
    settings_requested = Signal()
    open_psx_requested = Signal(Path)
    preparation_resume_requested = Signal(Path)

    def __init__(
        self,
        session: Session,
        coordinator: WorkerCoordinator,
        parent=None,
        *,
        metashape_available_provider: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__("Sélection du dataset", parent)
        self._session = session
        self._coordinator = coordinator
        self._metashape_available_provider = metashape_available_provider
        self._scan_state = "empty"  # "empty" | "missing" | "error" | "ok"
        self._candidate_count = 0
        self._analyze_base_tooltip = ""
        self._artifacts: SourceArtifacts | None = None
        self._workflow_state: WorkflowUiState | None = None
        self._controls_enabled = True

        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        row = QHBoxLayout()
        row.setSpacing(10)
        self.folder_edit = QLineEdit()
        self.folder_edit.setPlaceholderText("Dossier contenant les photographies…")
        self.folder_edit.setMinimumHeight(40)
        self.browse_button = QPushButton("Parcourir…")
        enlarge_primary(self.browse_button)
        self.browse_button.clicked.connect(self._browse_folder)
        row.addWidget(self.folder_edit, 1)
        row.addWidget(self.browse_button)

        self.candidate_label = QLabel("Aucun dossier sélectionné.")
        self.candidate_label.setStyleSheet("color: #9aa3b2;")
        row.addWidget(self.candidate_label)

        self.analyze_button = accent(QPushButton(self._ANALYZE_BUTTON_DEFAULT))
        enlarge_primary(self.analyze_button)
        self.analyze_button.setEnabled(False)
        self.analyze_button.clicked.connect(self._on_analyze_clicked)
        row.addWidget(self.analyze_button)

        self.settings_button = QPushButton("Paramètres…")
        self.settings_button.clicked.connect(self.settings_requested.emit)
        row.addWidget(self.settings_button)
        layout.addLayout(row)

        # Bandeau d'artefacts préexistants (détection légère, sans analyse).
        self.artifacts_bar = QFrame(self)
        self.artifacts_bar.setObjectName("artifactsBar")
        self.artifacts_bar.setStyleSheet(
            "QFrame#artifactsBar { background: #1b2330; border: 1px solid #2f3b4f;"
            " border-radius: 8px; }"
        )
        artifacts_layout = QHBoxLayout(self.artifacts_bar)
        artifacts_layout.setContentsMargins(8, 4, 8, 4)
        artifacts_layout.setSpacing(8)
        self.artifacts_state_label = QLabel("")
        self.artifacts_state_label.setObjectName("artifactsState")
        self.artifacts_state_label.setTextFormat(Qt.PlainText)
        artifacts_layout.addWidget(self.artifacts_state_label)
        self.artifacts_summary_label = QLabel("")
        self.artifacts_summary_label.setObjectName("artifactsSummary")
        self.artifacts_summary_label.setTextFormat(Qt.PlainText)
        self.artifacts_summary_label.setWordWrap(True)
        self.artifacts_summary_label.setStyleSheet(
            "QLabel#artifactsSummary { color: #cbd5e1; background: transparent;"
            " border: none; }"
        )
        self.artifacts_summary_label.setSizePolicy(
            QSizePolicy.Expanding, QSizePolicy.Preferred
        )
        artifacts_layout.addWidget(self.artifacts_summary_label, 1)
        self.prep_resume_button = QPushButton("Aller à la préparation (reprise)")
        self.prep_resume_button.clicked.connect(self._on_prep_resume_clicked)
        artifacts_layout.addWidget(self.prep_resume_button)
        self.open_psx_button = QPushButton("Ouvrir le projet Metashape")
        self.open_psx_button.clicked.connect(self._on_open_psx_clicked)
        artifacts_layout.addWidget(self.open_psx_button)
        self.artifacts_bar.hide()
        layout.addWidget(self.artifacts_bar)

        # Debounce : scan après une pause de frappe.
        self._scan_timer = QTimer(self)
        self._scan_timer.setSingleShot(True)
        self._scan_timer.setInterval(400)
        self._scan_timer.timeout.connect(self.update_candidate_count)
        self.folder_edit.textChanged.connect(self._on_folder_text_changed)

    def folder_path_text(self) -> str:
        return self.folder_edit.text().strip()

    def stop_scan_timer(self) -> None:
        self._scan_timer.stop()

    def _on_folder_text_changed(self, _text: str) -> None:
        self._artifacts = None
        self._render_artifacts()
        self._scan_timer.start()

    def set_analyze_enabled(self, enabled: bool) -> None:
        self.analyze_button.setEnabled(enabled)

    def set_analysis_controls_enabled(self, enabled: bool, reason: str = "") -> None:
        self._controls_enabled = bool(enabled)
        self.folder_edit.setEnabled(enabled)
        self.browse_button.setEnabled(enabled)
        self.settings_button.setEnabled(enabled)
        tooltip = "" if enabled else (reason or self._DEFAULT_BUSY_CONTROL_REASON)
        for widget in (self.folder_edit, self.browse_button, self.settings_button):
            widget.setToolTip(tooltip)
        self._apply_artifacts_controls()

    @classmethod
    def _busy_control_reason(cls, task: WorkerTask) -> str:
        return cls._BUSY_CONTROL_REASONS.get(task, cls._DEFAULT_BUSY_CONTROL_REASON)

    def refresh_enabled(self, *, busy_task: WorkerTask | None = None) -> None:
        """Réévalue verrouillages et infobulles sans relire le disque."""
        task = busy_task if busy_task is not None else self._coordinator.active_task
        busy = task is not WorkerTask.IDLE or self._coordinator.is_busy
        self.set_analysis_controls_enabled(
            not busy, self._busy_control_reason(task) if busy else ""
        )
        self._apply_analyze_button_state(busy=busy)
        self._render_artifacts()

    def apply_workflow_state(self, state: WorkflowUiState) -> None:
        """Mémorise l'état dérivé pour distinguer dataset analysé et dossier ouvert."""
        self._workflow_state = state
        self._render_artifacts()

    def _metashape_available(self) -> bool:
        if self._metashape_available_provider is None:
            return True
        try:
            return bool(self._metashape_available_provider())
        except Exception:  # noqa: BLE001
            return False

    def _prep_resume_tooltip(self, artifacts: SourceArtifacts) -> str:
        if self._is_same_report_folder(artifacts.folder):
            if (
                self._workflow_state is not None
                and self._workflow_state.is_prepared
            ):
                return (
                    "Ouvre l'espace Préparer le dataset : la préparation est terminée, "
                    "le bilan reste consultable."
                )
            if self._session.analysis_stale:
                return (
                    "Ouvre l'espace Préparer le dataset (analyse obsolète : relancez "
                    "l'analyse avant de reprendre la préparation)."
                )
            return (
                "Ouvre l'espace Préparer le dataset : le précontrôle proposera de "
                "reprendre la préparation existante ou de l'archiver."
            )
        return (
            "Lance l'analyse de ce dossier (nécessaire avant la reprise), puis ouvre "
            "l'espace Préparer le dataset pour reprendre la préparation existante."
        )

    @staticmethod
    def _format_psx_mtime(modified_ns: int) -> str:
        try:
            moment = datetime.fromtimestamp(modified_ns / 1_000_000_000)
        except (OSError, OverflowError, ValueError):
            return ""
        return moment.strftime("%d/%m/%Y %H:%M")

    @classmethod
    def _psx_menu_label(cls, project: PsxProject) -> str:
        parts = [project.name]
        stamp = cls._format_psx_mtime(project.modified_ns)
        if stamp:
            parts.append(f"modifié le {stamp}")
        if project.matches_folder:
            parts.append("nom du dossier")
        return " — ".join(parts)

    @staticmethod
    def _pluralized_psx_files(count: int) -> str:
        suffix = "s" if count > 1 else ""
        return f"{count} fichier{suffix} .psx ignoré{suffix}"

    def _psx_summary_text(self, artifacts: SourceArtifacts) -> str:
        projects = artifacts.psx_projects
        ignored = artifacts.ignored_psx
        if projects:
            names = [project.name for project in projects]
            prefix = (
                "Projets Metashape : " if len(names) > 1 else "Projet Metashape : "
            )
            text = prefix + ", ".join(names[: self._PSX_SUMMARY_MAX_NAMES])
            remaining = len(names) - self._PSX_SUMMARY_MAX_NAMES
            if remaining > 0:
                suffix = "s" if remaining > 1 else ""
                text += f" (+ {remaining} autre{suffix})"
            if ignored:
                text += " — " + self._pluralized_psx_files(len(ignored))
            return text
        if not ignored:
            return ""
        if len(ignored) == 1:
            return (
                "Projet Metashape : aucun projet valide — "
                + self._pluralized_psx_files(1)
                + f" ({ignored[0].reason})"
            )
        return (
            "Projet Metashape : aucun projet valide — "
            + self._pluralized_psx_files(len(ignored))
            + " (détails dans l'infobulle)"
        )

    def _summary_tooltip(self, artifacts: SourceArtifacts) -> str:
        sections: list[str] = []
        if artifacts.psx_projects:
            most_recent = max(
                artifacts.psx_projects, key=lambda project: project.modified_ns
            )
            most_recent_name = (
                None if most_recent.matches_folder else most_recent.name
            )
            lines = ["Projets Metashape détectés :"]
            for project in artifacts.psx_projects:
                line = project.name
                if project.matches_folder:
                    line += " (nom du dossier)"
                if project.name == most_recent_name:
                    line += " (le plus récent)"
                lines.append(line)
            sections.append("\n".join(lines))
        if artifacts.ignored_psx:
            lines = ["Fichiers .psx ignorés :"]
            for item in artifacts.ignored_psx:
                lines.append(f"{item.name} : {item.reason}")
            sections.append("\n".join(lines))
        return "\n\n".join(sections)

    def _open_psx_tooltip(self, artifacts: SourceArtifacts) -> str:
        projects = artifacts.psx_projects
        if len(projects) == 1:
            project = projects[0]
            path = artifacts.folder / project.name
            text = (
                f"Ouvre directement le projet « {project.name} » dans Metashape, "
                f"sans analyse préalable : {path}."
            )
        else:
            if any(project.matches_folder for project in projects):
                order = (
                    "celui qui porte le nom du dossier est proposé en premier, "
                    "puis par date de modification récente"
                )
            else:
                order = "du plus récemment modifié au plus ancien"
            text = (
                f"Ouvre la liste des {len(projects)} projets Metashape détectés "
                f"pour en choisir un à ouvrir dans Metashape, sans analyse "
                f"préalable ({order})."
            )
        count = len(artifacts.ignored_psx)
        if count:
            text += (
                f"\n{self._pluralized_psx_files(count)} (voir l'infobulle du résumé)."
            )
        return text

    def _build_psx_menu(self) -> QMenu:
        menu = QMenu(self)
        artifacts = self._artifacts
        if artifacts is None:
            return menu
        for project in artifacts.psx_projects:
            action = menu.addAction(self._psx_menu_label(project))
            action.setData(project.name)
        return menu

    def _exec_psx_menu(self, menu: QMenu):
        """Affiche le menu sous le bouton ; hook remplaçable en test."""
        anchor = self.open_psx_button.mapToGlobal(
            self.open_psx_button.rect().bottomLeft()
        )
        return menu.exec(anchor)

    def _apply_artifacts_controls(self) -> None:
        artifacts = self._artifacts
        if artifacts is None or not artifacts.has_any:
            return
        busy = not self._controls_enabled
        self.prep_resume_button.setEnabled(not busy)
        self.prep_resume_button.setToolTip(
            self._BUSY_ARTIFACT_TOOLTIP
            if busy
            else self._prep_resume_tooltip(artifacts)
        )
        if busy:
            open_enabled, open_tooltip = False, self._BUSY_ARTIFACT_TOOLTIP
        elif not self._metashape_available():
            open_enabled, open_tooltip = False, self._NO_METASHAPE_TOOLTIP
        else:
            open_enabled, open_tooltip = True, self._open_psx_tooltip(artifacts)
        self.open_psx_button.setEnabled(open_enabled)
        self.open_psx_button.setToolTip(open_tooltip)

    def _render_artifacts(self) -> None:
        artifacts = self._artifacts
        if artifacts is None or not artifacts.has_any:
            self.artifacts_summary_label.setToolTip("")
            self.artifacts_bar.hide()
            return
        same_report = self._is_same_report_folder(artifacts.folder)
        if same_report:
            state_text = "Dataset analysé"
            state_style = (
                "QLabel#artifactsState { padding: 2px 8px; border-radius: 8px;"
                " background: #143524; color: #4ade80; font-weight: 600;"
                " border: none; }"
            )
            state_tip = "Un rapport d'analyse correspond à ce dossier."
        else:
            state_text = "Dossier ouvert (non analysé)"
            state_style = (
                "QLabel#artifactsState { padding: 2px 8px; border-radius: 8px;"
                " background: #3a2c14; color: #fbbf24; font-weight: 600;"
                " border: none; }"
            )
            state_tip = (
                "Dossier sélectionné non analysé : les artefacts présents sont "
                "détectés sans analyse EXIF ni Pillow ; aucune analyse n'est lancée "
                "automatiquement."
            )
        self.artifacts_state_label.setText(state_text)
        self.artifacts_state_label.setStyleSheet(state_style)
        self.artifacts_state_label.setToolTip(state_tip)

        parts: list[str] = []
        if artifacts.has_prep_artifacts:
            names: list[str] = []
            prefix = artifacts.prep_dir_rel.rstrip("/") + "/"
            if artifacts.has_plan:
                names.append(prefix + "preparation_plan.json")
            if artifacts.has_mapping:
                names.append(prefix + "rename_mapping.csv")
            parts.append("Préparation existante : " + ", ".join(names))
        psx_summary = self._psx_summary_text(artifacts)
        if psx_summary:
            parts.append(psx_summary)
        self.artifacts_summary_label.setText(
            "Artefacts détectés — " + " ; ".join(parts)
        )
        self.artifacts_summary_label.setToolTip(self._summary_tooltip(artifacts))

        self.prep_resume_button.setVisible(artifacts.has_prep_artifacts)
        if artifacts.has_prep_artifacts:
            if (
                same_report
                and self._workflow_state is not None
                and self._workflow_state.is_prepared
            ):
                self.prep_resume_button.setText("Voir le bilan de la préparation")
            elif same_report:
                self.prep_resume_button.setText("Aller à la préparation (reprise)")
            else:
                self.prep_resume_button.setText(
                    "Analyser et reprendre la préparation…"
                )
        has_projects = bool(artifacts.psx_projects)
        self.open_psx_button.setVisible(has_projects)
        if len(artifacts.psx_projects) > 1:
            self.open_psx_button.setText("Choisir un projet Metashape…")
        else:
            self.open_psx_button.setText("Ouvrir le projet Metashape")
        self.artifacts_bar.show()
        self._apply_artifacts_controls()

    def _on_prep_resume_clicked(self) -> None:
        artifacts = self._artifacts
        if (
            artifacts is None
            or not artifacts.has_prep_artifacts
            or not self._controls_enabled
        ):
            return
        self.preparation_resume_requested.emit(artifacts.folder)

    def _on_open_psx_clicked(self) -> None:
        artifacts = self._artifacts
        if (
            artifacts is None
            or not artifacts.psx_projects
            or not self._controls_enabled
            or self._coordinator.is_busy
        ):
            return
        if len(artifacts.psx_projects) == 1:
            self.open_psx_requested.emit(
                artifacts.folder / artifacts.psx_projects[0].name
            )
            return
        menu = self._build_psx_menu()
        chosen = self._exec_psx_menu(menu)
        if chosen is None:
            return
        name = chosen.data()
        if not isinstance(name, str) or not name:
            return
        if (
            not self._controls_enabled
            or self._coordinator.is_busy
            or self._artifacts is None
        ):
            return
        self.open_psx_requested.emit(self._artifacts.folder / name)

    def _disabled_analyze_tooltip(self) -> str:
        if self._scan_state == "missing":
            return "Dossier introuvable."
        if self._scan_state == "error":
            return "Dossier illisible."
        if self._scan_state == "ok" and self._candidate_count <= 0:
            return "Aucun fichier candidat : impossible de lancer l'analyse."
        return "Aucun dossier sélectionné."

    def _apply_analyze_button_state(self, *, busy: bool) -> None:
        if busy:
            self.analyze_button.setEnabled(False)
            self.analyze_button.setToolTip(self._BUSY_ANALYZE_TOOLTIP)
            return
        if self._scan_state == "ok" and self._candidate_count > 0:
            self.analyze_button.setEnabled(True)
            self.analyze_button.setToolTip(self._analyze_base_tooltip)
            return
        self.analyze_button.setEnabled(False)
        self.analyze_button.setToolTip(self._disabled_analyze_tooltip())

    def set_missing_folder(self) -> None:
        self.candidate_label.setText("Dossier introuvable.")
        self.analyze_button.setEnabled(False)
        self._artifacts = None
        self._render_artifacts()

    def _on_analyze_clicked(self) -> None:
        raw = self.folder_edit.text().strip()
        if not raw:
            return
        self.analysis_requested.emit(Path(raw))

    def _browse_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Choisir le dossier source")
        if folder:
            self.folder_edit.setText(folder)

    def _is_same_report_folder(self, folder: Path) -> bool:
        report = self._session.report
        if report is None:
            return False
        report_path = Path(report.source_path)
        try:
            return report_path.resolve() == folder.resolve()
        except OSError:
            return report_path == folder

    def refresh_analyze_button(self) -> None:
        raw = self.folder_edit.text().strip()
        folder = Path(raw) if raw else None
        if (
            self._session.report is not None
            and folder is not None
            and self._is_same_report_folder(folder)
        ):
            if self._session.analysis_stale:
                self.analyze_button.setText(self._ANALYZE_BUTTON_STALE)
                self._analyze_base_tooltip = (
                    "Les fichiers ont été modifiés depuis l'analyse : relancez l'analyse."
                )
                set_button_accent(self.analyze_button, True)
            else:
                self.analyze_button.setText(self._ANALYZE_BUTTON_REANALYZE)
                self._analyze_base_tooltip = "Une analyse est déjà affichée pour ce dossier."
                set_button_accent(self.analyze_button, False)
            self.analyze_button.setToolTip(self._analyze_base_tooltip)
            return

        self.analyze_button.setText(self._ANALYZE_BUTTON_DEFAULT)
        if self._session.report is not None and folder is not None:
            self._analyze_base_tooltip = (
                "Un autre dataset est affiché : lancer l'analyse demandera confirmation "
                "avant de le remplacer."
            )
        else:
            self._analyze_base_tooltip = ""
        self.analyze_button.setToolTip(self._analyze_base_tooltip)
        set_button_accent(self.analyze_button, True)

    def confirm_restart_analysis(self, folder: Path, *, downstream_open: bool) -> bool:
        """Confirmation avant de remplacer l'analyse affichée.

        ``True`` sans dialogue si aucun rapport, ou si l'analyse du même dossier est
        obsolète.
        """
        if self._session.report is None:
            return True
        same_folder = self._is_same_report_folder(folder)
        if self._session.analysis_stale and same_folder:
            return True

        rejected = 0
        if self._session.store is not None:
            rejected = self._session.store.counts().get("rejected", 0)

        if same_folder:
            title = "Relancer l'analyse"
            lines = [
                "Une analyse est déjà affichée pour ce dossier.",
                (
                    "Relancer l'analyse effacera les résultats actuels "
                    "et réinitialisera l'affichage."
                ),
            ]
        else:
            title = "Analyser un autre dossier"
            lines = [
                "Une analyse est déjà ouverte pour un autre dossier.",
                "Lancer cette analyse remplacera les résultats actuellement affichés.",
            ]

        if rejected > 0 and not downstream_open:
            lines.append(
                f"\nAttention : {rejected} photographie(s) marquée(s) « Rejetée » "
                "n'ont pas encore été préparées ; ces décisions de tri seront perdues."
            )
        elif downstream_open:
            lines.append(
                "\nLes étapes suivantes déjà ouvertes (rapports, Metashape, EXIF) "
                "seront masquées jusqu'à la fin de la nouvelle analyse."
            )

        lines.append("\nSouhaitez-vous continuer ?")
        answer = QMessageBox.question(
            self,
            title,
            "\n".join(lines),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        return answer == QMessageBox.Yes

    def update_candidate_count(self) -> None:
        self.refresh_analyze_button()
        running = self._coordinator.is_busy
        raw = self.folder_edit.text().strip()
        if not raw:
            self._scan_state = "empty"
            self._candidate_count = 0
            self.candidate_label.setText("Aucun dossier sélectionné.")
            self._artifacts = None
            self._render_artifacts()
            self._apply_analyze_button_state(busy=running)
            return
        folder = Path(raw)
        if not folder.is_dir():
            self._scan_state = "missing"
            self._candidate_count = 0
            self.candidate_label.setText("Dossier introuvable.")
            self._artifacts = None
            self._render_artifacts()
            self._apply_analyze_button_state(busy=running)
            return
        try:
            scan = dataset_scanner.scan_dataset(folder, self._session.config)
        except OSError as exc:
            self._scan_state = "error"
            self._candidate_count = 0
            self.candidate_label.setText(f"Dossier illisible ({exc.strerror or exc}).")
            self._artifacts = None
            self._render_artifacts()
            self._apply_analyze_button_state(busy=running)
            return
        self._scan_state = "ok"
        self._candidate_count = len(scan.candidates)
        self.candidate_label.setText(str(self._candidate_count) + " fichier(s) candidat(s).")
        self._artifacts = detect_source_artifacts(folder, self._session.config)
        self._render_artifacts()
        self._apply_analyze_button_state(busy=running)
