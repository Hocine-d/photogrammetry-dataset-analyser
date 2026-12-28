"""Bandeau de contexte persistant et stepper des 4 espaces de travail."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPolygonF
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from gui.ui_helpers import ClickableLabel
from gui.workflow_state import WorkflowUiState

_APP_ICON_PATH = Path(__file__).resolve().parents[1] / "resources" / "icon.svg"
_APP_ICON_SIZE = 26

SPACE_TITLES: tuple[str, ...] = (
    "1. Analyse et vue globale",
    "2. Explorer et trier",
    "3. Appliquer les rejets et renommer",
    "4. Rapports et édition métadonnées",
)

_STATE_WORDS = {
    "active": "actif",
    "locked": "verrouillé",
    "available": "disponible",
    "done": "terminé",
    "warning": "avertissement",
    "stale": "obsolète",
}


class _StepButton(QPushButton):
    """Bouton d'étape avec flèche droite ; la dernière étape n'a pas de tête."""

    _ARROW_GRAY = QColor("#6b7280")
    _ARROW_ACTIVE = QColor("#86efac")
    _ARROW_WIDTH = 14.0
    _ARROW_RIGHT_MARGIN = 14.0
    _SHAFT_HEIGHT = 2.5
    _HEAD_LENGTH = 6.0
    _HEAD_HALF_HEIGHT = 4.5

    def __init__(
        self,
        text: str,
        *,
        arrow_head: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(text, parent)
        self.arrow_head = bool(arrow_head)

    def arrow_color(self) -> QColor:
        """Vert clair pour l'espace courant (`active`), gris pour tous les autres.

        La couleur de la flèche est indépendante de la surbrillance du bouton :
        une étape terminée (`done`, bordure verte) conserve une flèche grisée.
        """
        if self.property("stepState") == "active":
            return QColor(self._ARROW_ACTIVE)
        return QColor(self._ARROW_GRAY)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(Qt.NoPen)
        painter.setBrush(self.arrow_color())
        tip_x = float(self.width()) - self._ARROW_RIGHT_MARGIN
        base_x = tip_x - self._ARROW_WIDTH
        center_y = float(self.height()) / 2.0
        half_shaft = self._SHAFT_HEIGHT / 2.0
        if not self.arrow_head:
            painter.drawRect(
                QRectF(
                    base_x,
                    center_y - half_shaft,
                    self._ARROW_WIDTH,
                    self._SHAFT_HEIGHT,
                )
            )
            return
        head_x = tip_x - self._HEAD_LENGTH
        painter.drawPolygon(
            QPolygonF(
                [
                    QPointF(base_x, center_y - half_shaft),
                    QPointF(head_x, center_y - half_shaft),
                    QPointF(head_x, center_y - self._HEAD_HALF_HEIGHT),
                    QPointF(tip_x, center_y),
                    QPointF(head_x, center_y + self._HEAD_HALF_HEIGHT),
                    QPointF(head_x, center_y + half_shaft),
                    QPointF(base_x, center_y + half_shaft),
                ]
            )
        )


class WorkflowNav(QWidget):
    """Bandeau dataset (état synthétique, ouverture, Paramètres…) + stepper 4 espaces."""

    space_requested = Signal(int)
    settings_requested = Signal()
    open_dataset_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._current_space = 0
        self._space_enabled = [True, False, False, False]
        self._space_states = ["active", "locked", "locked", "locked"]
        self._space_details = ["", "", "", ""]
        self._preparation_space_visited = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        # --- Bandeau de contexte ---
        self.context_banner = QFrame(self)
        self.context_banner.setObjectName("contextBanner")
        self.context_banner.setStyleSheet(
            "QFrame#contextBanner { background: #1d2027; border: 1px solid #2a2e38;"
            " border-radius: 10px; }"
        )
        banner_layout = QVBoxLayout(self.context_banner)
        banner_layout.setContentsMargins(12, 8, 12, 8)
        banner_layout.setSpacing(4)
        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)
        self.app_icon_label = QLabel()
        self.app_icon_label.setObjectName("appIcon")
        self.app_icon_label.setFixedSize(_APP_ICON_SIZE, _APP_ICON_SIZE)
        self.app_icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.app_icon_label.setToolTip("Photogrammetry Dataset Analyser")
        app_icon = QIcon(str(_APP_ICON_PATH))
        if not app_icon.isNull():
            self.app_icon_label.setPixmap(
                app_icon.pixmap(
                    QSize(_APP_ICON_SIZE, _APP_ICON_SIZE),
                    self.devicePixelRatioF(),
                )
            )
        top_row.addWidget(self.app_icon_label, 0, Qt.AlignmentFlag.AlignVCenter)
        self.title_label = QLabel("Photogrammetry Dataset Analyser")
        self.title_label.setObjectName("headerTitle")
        top_row.addWidget(self.title_label)
        top_row.addStretch(1)
        self.open_dataset_button = QPushButton("Ouvrir le dossier")
        self.open_dataset_button.setEnabled(False)
        self.open_dataset_button.setToolTip(
            "Aucun dataset analysé : lancez d'abord une analyse."
        )
        self.open_dataset_button.clicked.connect(self.open_dataset_requested.emit)
        top_row.addWidget(self.open_dataset_button)
        self.settings_button = QPushButton("Paramètres…")
        self.settings_button.clicked.connect(self.settings_requested.emit)
        top_row.addWidget(self.settings_button)
        banner_layout.addLayout(top_row)

        dataset_row = QHBoxLayout()
        dataset_row.setContentsMargins(0, 0, 0, 0)
        dataset_row.setSpacing(8)
        self.dataset_caption = QLabel("Dossier actif :")
        self.dataset_caption.setStyleSheet("color: #9aa3b2; background: transparent;")
        dataset_row.addWidget(self.dataset_caption)
        self.no_dataset_label = QLabel("aucun dataset analysé")
        self.no_dataset_label.setStyleSheet("color: #9aa3b2; background: transparent;")
        dataset_row.addWidget(self.no_dataset_label)
        self.dataset_label = ClickableLabel()
        self.dataset_label.setObjectName("headerDataset")
        self.dataset_label.setStyleSheet("color: #9aa3b2; font-size: 13pt;")
        self.dataset_label.setTextFormat(Qt.PlainText)
        self.dataset_label.setTextInteractionFlags(Qt.NoTextInteraction)
        self.dataset_label.setAlignment(Qt.AlignLeft | Qt.AlignBottom)
        self.dataset_label.setMaximumWidth(520)
        self.dataset_label.setMinimumWidth(0)
        self.dataset_label.setCursor(Qt.PointingHandCursor)
        self.dataset_label.hide()
        dataset_row.addWidget(self.dataset_label)
        self.dataset_state_label = QLabel("Aucune analyse")
        self.dataset_state_label.setObjectName("datasetState")
        self.dataset_state_label.setStyleSheet(
            "QLabel#datasetState { padding: 2px 10px; border-radius: 9px;"
            " background: #262b35; color: #9aa3b2; font-weight: 600; }"
        )
        dataset_row.addWidget(self.dataset_state_label)
        dataset_row.addStretch(1)
        banner_layout.addLayout(dataset_row)
        layout.addWidget(self.context_banner)

        # --- Stepper horizontal ---
        self.stepper_bar = QWidget(self)
        self.stepper_bar.setObjectName("stepperBar")
        stepper_layout = QHBoxLayout(self.stepper_bar)
        stepper_layout.setContentsMargins(0, 0, 0, 0)
        stepper_layout.setSpacing(8)
        buttons: list[QPushButton] = []
        for index, title in enumerate(SPACE_TITLES):
            button = _StepButton(title, arrow_head=index < len(SPACE_TITLES) - 1)
            button.setObjectName("stepButton")
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(
                lambda _checked=False, target=index: self.space_requested.emit(target)
            )
            stepper_layout.addWidget(button, 1)
            buttons.append(button)
        self.step_buttons: tuple[QPushButton, ...] = tuple(buttons)
        self.source_step_button = buttons[0]
        self.explorer_step_button = buttons[1]
        self.prepare_step_button = buttons[2]
        self.outputs_step_button = buttons[3]
        layout.addWidget(self.stepper_bar)
        self.set_current_space(0)

    def set_open_enabled(self, enabled: bool, tooltip: str = "") -> None:
        self.open_dataset_button.setEnabled(bool(enabled))
        self.open_dataset_button.setToolTip(
            tooltip
            if not enabled
            else "Ouvrir le dossier du dataset analysé dans l'explorateur système."
        )

    def set_dataset_available(self, available: bool) -> None:
        """Affiche/masque le nom du dataset actif et active le bouton d'ouverture."""
        available = bool(available)
        if available:
            self.no_dataset_label.hide()
            self.dataset_label.show()
        else:
            self.dataset_label.hide()
            self.no_dataset_label.show()
        self.set_open_enabled(
            available,
            "Aucun dataset analysé : lancez d'abord une analyse.",
        )

    def _set_dataset_display(self, available: bool) -> None:
        self.set_dataset_available(available)

    def _dataset_state_text(self, state: WorkflowUiState) -> tuple[str, str]:
        if state.worker_active:
            if state.active_task == "ANALYSIS":
                return "En cours", "#8ab4ff"
            if state.active_task == "PREPARATION":
                return "En cours", "#8ab4ff"
            if state.active_task == "METASHAPE":
                return "En cours", "#8ab4ff"
            if state.active_task == "EXIF":
                return "En cours", "#8ab4ff"
            return "En cours", "#8ab4ff"
        if not state.has_report:
            return "Aucune analyse", "#9aa3b2"
        if state.dataset_state == "stale":
            return "Obsolète", "#ef4444"
        if state.dataset_state == "prepared_with_anomalies":
            return "Préparé — anomalies", "#f59e0b"
        if state.dataset_state == "prepared":
            return "Préparé", "#22c55e"
        return "À trier", "#f0b429"

    def _compute_space_states(self, state: WorkflowUiState) -> None:
        has_report = state.has_report
        enabled = [True, has_report, has_report, has_report]
        states = ["available", "locked", "locked", "locked"]
        details = [
            "Sélection du dossier source, analyse, progression et vue globale du dataset.",
            "",
            "",
            "",
        ]
        if not has_report:
            self._preparation_space_visited = False
            details[1] = "Lancez d'abord une analyse pour explorer et trier les photographies."
            details[2] = "Lancez d'abord une analyse pour préparer le dataset."
            details[3] = "Lancez d'abord une analyse pour accéder aux exports et outils."
        else:
            # Une analyse effectuée vaut étape terminée.
            states[0] = "done"
            if self._current_space == 2:
                self._preparation_space_visited = True
            details[1] = (
                "Explorer et trier les résultats (lecture seule après préparation ou si "
                "l'analyse est obsolète)."
            )
            if self._preparation_space_visited:
                states[1] = "done"
            if state.dataset_state == "stale":
                states[1] = "stale"
                details[1] += " Analyse obsolète : consultation seule."
                states[2] = "stale"
                details[2] = (
                    "Analyse obsolète : relancez l'analyse avant de préparer le dataset ; "
                    "le bilan précédent reste consultable."
                )
                states[3] = "warning"
                details[3] = (
                    "Exports et outils disponibles avec avertissement : les données "
                    "reflètent l'analyse antérieure."
                )
            elif state.dataset_state == "prepared":
                states[1] = "done"
                states[2] = "done"
                details[2] = "Préparation effectuée : consultez le bilan ci-dessous."
                details[3] = "Exports, Metashape et outils EXIF disponibles."
            elif state.dataset_state == "prepared_with_anomalies":
                states[1] = "done"
                states[2] = "warning"
                details[2] = "Préparation terminée avec des anomalies : consultez le bilan."
                states[3] = "warning"
                details[3] = "Exports disponibles ; quelques opérations sont à examiner."
            elif state.dataset_state == "preparation_cancelled":
                states[2] = "warning"
                details[2] = (
                    "Préparation interrompue : reprise possible depuis cet espace."
                )
                details[3] = "Exports, Metashape et outils EXIF disponibles."
            else:
                details[2] = "Configurer et exécuter la préparation du dataset."
                details[3] = "Exports, Metashape et outils EXIF disponibles."
            if state.worker_active:
                details[0] = "Une opération est en cours : consultez sa progression."
                if state.active_task == "PREPARATION":
                    states[2] = "active" if self._current_space == 2 else "available"
                elif state.active_task == "ANALYSIS":
                    states[0] = "active"
        # Tout espace accessible dont l'état n'a pas été spécialisé est disponible.
        for index in range(4):
            if enabled[index] and states[index] == "locked":
                states[index] = "available"
        self._space_enabled = enabled
        self._space_details = details
        # L'espace courant est signalé actif s'il est accessible.
        for index in range(4):
            if index == self._current_space and enabled[index]:
                states[index] = "active"
            elif states[index] == "active":
                states[index] = "available"
        self._space_states = states
        self._apply_step_buttons()

    def _apply_step_buttons(self) -> None:
        for index, button in enumerate(self.step_buttons):
            enabled = self._space_enabled[index]
            state = self._space_states[index]
            button.setEnabled(enabled)
            button.setChecked(index == self._current_space)
            button.setProperty("stepState", state)
            state_word = _STATE_WORDS.get(state, state)
            detail = self._space_details[index] or SPACE_TITLES[index]
            button.setToolTip(f"{SPACE_TITLES[index]} — {state_word} : {detail}")
            style = button.style()
            if style is not None:
                style.unpolish(button)
                style.polish(button)
            button.update()

    def apply_workflow_state(
        self,
        state: WorkflowUiState,
        *,
        dataset_available: bool | None = None,
    ) -> None:
        """Met à jour l'état synthétique, les boutons du bandeau et le stepper."""
        available = state.has_report if dataset_available is None else bool(dataset_available)
        self._set_dataset_display(available)
        text, color = self._dataset_state_text(state)
        self.dataset_state_label.setText(text)
        self.dataset_state_label.setStyleSheet(
            f"QLabel#datasetState {{ padding: 2px 10px; border-radius: 9px;"
            f" background: #262b35; color: {color}; font-weight: 600; }}"
        )
        self.dataset_state_label.setToolTip(
            text if state.active_task == "IDLE" else f"{text} ({state.active_task})"
        )
        if state.worker_active:
            self.settings_button.setEnabled(False)
            self.settings_button.setToolTip(
                "Une opération est en cours : les paramètres sont verrouillés."
            )
        else:
            self.settings_button.setEnabled(True)
            self.settings_button.setToolTip("")
        self._compute_space_states(state)

    def set_current_space(self, index: int) -> None:
        if not 0 <= index < len(self.step_buttons):
            return
        self._current_space = int(index)
        if self._current_space == 2 and self._space_enabled[2]:
            self._preparation_space_visited = True
        for button_index in range(4):
            if button_index == self._current_space:
                self._space_states[button_index] = "active"
            elif self._space_states[button_index] == "active":
                self._space_states[button_index] = "available"
        self._apply_step_buttons()

    @property
    def current_space(self) -> int:
        return self._current_space
