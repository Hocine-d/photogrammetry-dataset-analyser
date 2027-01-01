"""Espace Préparer le dataset — déplacement des rejets et renommage."""

from __future__ import annotations

import logging
from collections.abc import Callable
from html import escape as html_escape
from pathlib import Path
from typing import cast

from PySide6.QtCore import QSize, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from core.decisions import DecisionSnapshot, DecisionStore
from core.exceptions import PreparationRefusedError, RenamingConflictError
from core.models import PhotoStatus, PreparationPrecheck
from gui.preparation_errors import (
    conflicts_message,
    extract_archive_paths,
    folder_display_name,
    format_archive_partial_details,
    is_archive_permission_error,
)
from gui.session import Session
from gui.ui_helpers import (
    ClickableLabel,
    ClickableWrappingLabel,
    WrappingLabel,
    accent,
    enlarge_primary,
    set_neutral_checkbox_style,
)
from gui.worker_runner import WorkerCoordinator, WorkerTask
from gui.workers import PreparationPrecheckWorker, PreparationWorker
from gui.workflow_state import WorkflowUiState
from services import dataset_preparer

LOGGER = logging.getLogger(__name__)


class _SummaryScrollArea(QScrollArea):
    """Zone de bilan dont la hauteur souhaitée suit le contenu, plafonnée à 220 px."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._content_height = 0

    def set_content_height(self, height: int) -> None:
        height = max(0, int(height))
        if height != self._content_height:
            self._content_height = height
            self.updateGeometry()

    def sizeHint(self) -> QSize:  # noqa: N802 (API Qt)
        hint = super().sizeHint()
        content = self.widget()
        needed = self._content_height
        if needed <= 0 and content is not None:
            needed = content.sizeHint().height()
        if needed > 0:
            return QSize(hint.width(), min(needed, self.maximumHeight()))
        return hint

    def minimumSizeHint(self) -> QSize:  # noqa: N802 (API Qt)
        hint = super().minimumSizeHint()
        content = self.widget()
        needed = self._content_height
        if needed <= 0 and content is not None:
            needed = content.sizeHint().height()
        if needed > 0:
            return QSize(hint.width(), min(needed, self.maximumHeight()))
        return hint


class PreparationPanel(QGroupBox):
    """Panneau de l'espace 3 « Appliquer les rejets et renommer » : précontrôle, aperçu et exécution de la préparation."""

    _PREP_BUTTON_RENAME = "Déplacer les rejets et renommer…"
    _PREP_BUTTON_KEEP_NAMES = "Déplacer les rejets uniquement…"
    _PREP_BUTTON_PRECHECK = "Précontrôle en cours…"
    _PREP_BUTTON_RUNNING = "Préparation en cours…"
    _PREP_BUTTON_RESUME = "Reprendre la préparation…"
    _START_INDEX_MIN = 0
    _START_INDEX_MAX = 999_999
    _START_INDEX_DEFAULT = 1
    _START_INDEX_TOOLTIP = "Numéro attribué à la première photographie renommée."
    _START_INDEX_KEEP_NAMES_TOOLTIP = (
        "Sans renommage (noms conservés) : la numérotation n'est pas utilisée."
    )
    _PREVIEW_RENAME_LIMIT = 3
    _PREVIEW_BLOCKED_LIMIT = 10
    _ANOMALY_DISPLAY_LIMIT = 20
    _PREP_HELP_RENAME = (
        "Déplace les photographies rejetées et non exploitables vers _Rejected/, puis "
        "renomme les photographies conservées selon le nom ci-dessus."
    )
    _PREP_HELP_KEEP_NAMES = (
        "Déplace les photographies rejetées et non exploitables vers _Rejected/. "
        "Les photographies conservées ne seront pas renommées et garderont les noms actuels."
    )

    status_message = Signal(str, object)
    progress_started = Signal(str)
    progress_updated = Signal(int, int, object)
    progress_finished = Signal()
    decision_controls_requested = Signal(bool)
    status_counts_refresh_requested = Signal()
    preparation_summary_ready = Signal(object)
    preparation_completed = Signal(object, bool)
    precheck_flow_finished = Signal()

    def __init__(
        self,
        session: Session,
        coordinator: WorkerCoordinator,
        parent=None,
        *,
        start_worker: Callable | None = None,
        precheck_dialog_hook: Callable[[PreparationPrecheck], str] | None = None,
        error_dialog_hook: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__("Préparer le dataset : Déplacement et renommage", parent)
        self._session = session
        self._coordinator = coordinator
        self._start_worker_fn = start_worker
        self._precheck_dialog_hook = precheck_dialog_hook
        self._error_dialog_hook = error_dialog_hook
        self._archive_partial_details: dict[str, object] | None = None
        self._precheck_preparer: dataset_preparer.DatasetPreparer | None = None
        self._in_precheck_flow = False
        self._resume_after_cancel = False
        self._inputs_locked = False
        self._name_error: str | None = None
        self._prep_dir_for_open: Path | None = None
        self._mapping_path_for_open: Path | None = None
        self._workflow_state: WorkflowUiState | None = None
        self._local_progress_active = False
        self.hide()

        layout = QGridLayout(self)
        layout.setColumnStretch(1, 1)
        # Interlignes resserrés de 2 px (6 -> 4 px) : les écarts entre les trois
        # lignes de texte de la colonne de gauche passent de 31 à 29 px, égaux.
        layout.setVerticalSpacing(4)
        self.dataset_name_edit = QLineEdit()
        # Même hauteur que start_index_spin (34 px : 1 px retiré en haut et en
        # bas par rapport à 36 px), centré dans la ligne de 40 px du bouton.
        self.dataset_name_edit.setFixedHeight(34)
        self.rename_label = QLabel("Renommer les photographies en :")
        self.rename_label.setTextFormat(Qt.PlainText)
        self.rename_label.setToolTip(
            "Le dossier contenant les photographies ne sera pas renommé. "
            "Renommez-le manuellement"
        )
        layout.addWidget(self.rename_label, 0, 0)
        layout.addWidget(self.dataset_name_edit, 0, 1)
        self.prepare_button = accent(QPushButton(self._PREP_BUTTON_RENAME))
        enlarge_primary(self.prepare_button)
        self.prepare_button.clicked.connect(self._start_preparation)
        layout.addWidget(self.prepare_button, 0, 2)
        # Ligne dédiée au numéro de départ : ne doit pas élargir la largeur
        # minimale de la ligne du nom (pas de défilement horizontal de l'espace).
        self.start_index_label = QLabel("Numérotation de départ :")
        self.start_index_label.setTextFormat(Qt.PlainText)
        self.start_index_label.setToolTip(self._START_INDEX_TOOLTIP)
        self.start_index_spin = QSpinBox()
        self.start_index_spin.setObjectName("startIndexSpin")
        self.start_index_spin.setRange(self._START_INDEX_MIN, self._START_INDEX_MAX)
        self.start_index_spin.setValue(self._START_INDEX_DEFAULT)
        # Hauteur fixe commune avec dataset_name_edit (34 px), centrée dans
        # la ligne de 36 px : 1 px de marge en haut et en bas.
        self.start_index_spin.setFixedHeight(34)
        # Zone de saisie simple : flèches d'incrémentation masquées par le style.
        # Ne pas utiliser ButtonSymbols.NoButtons : combiné à la feuille de style
        # applicative (padding sur QSpinBox), Qt réduit le QLineEdit interne à 1 px
        # et la valeur saisie devient invisible.
        self.start_index_spin.setStyleSheet(
            "QSpinBox#startIndexSpin::up-button,"
            " QSpinBox#startIndexSpin::down-button {"
            " width: 0px; height: 0px; border: none; }"
        )
        self.start_index_spin.setAlignment(Qt.AlignCenter)
        self.start_index_spin.setToolTip(self._START_INDEX_TOOLTIP)
        # Ligne 1 maintenue à 36 px : le champ numérotation (34 px) y est centré
        # avec 1 px en haut et en bas, et les trois lignes de texte de la colonne
        # de gauche gardent leur pas vertical égal (42 px d'origine à origine,
        # soit 29 px entre les bandes d'encre).
        layout.setRowMinimumHeight(1, 36)
        layout.addWidget(self.start_index_label, 1, 0)
        layout.addWidget(self.start_index_spin, 1, 1, Qt.AlignLeft)
        # L'aperçu dynamique est la continuation directe de la phrase d'aide
        # dans le même texte (l'ancien exemple statique a été supprimé) ; en
        # mode conservation des noms, seule la phrase d'aide est affichée.
        self.prep_help_label = WrappingLabel("")
        self.prep_help_label.setTextFormat(Qt.RichText)
        self.prep_help_label.setObjectName("prepHelp")
        self.prep_help_label.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.prep_help_label.setStyleSheet(
            "QLabel#prepHelp { color: #9aa3b2; background: transparent;"
            " border: none; }"
        )
        # Espacement haut par marges de contenu : 12 px + décalage interne 4 px
        # du RichText = origine de ligne à 16 px du haut, comme les libellés
        # centrés dans leur ligne de 40 px. Pas de ``padding`` QSS sur un QLabel
        # RichText (il décale le texte d'environ 3 px vers la droite).
        self.prep_help_label.setContentsMargins(0, 12, 0, 0)
        # Toute la largeur du panneau (colonnes 0 à 2) : le texte se poursuit
        # sous la colonne du bouton et de la case, y compris en fenêtre étroite.
        layout.addWidget(self.prep_help_label, 2, 0, 1, 3)
        self.keep_names_checkbox = QCheckBox("Garder les noms des photographies inchangés")
        set_neutral_checkbox_style(self.keep_names_checkbox, "keepNamesCheckbox")
        self.keep_names_checkbox.toggled.connect(self._on_keep_names_toggled)
        # Case sur la ligne du numéro de départ, colonne de droite inchangée.
        layout.addWidget(self.keep_names_checkbox, 1, 2, Qt.AlignVCenter)

        # Progression locale à hauteur fixe (32 px) : précontrôle et exécution.
        self.prep_progress_row = QWidget(self)
        self.prep_progress_row.setObjectName("prepProgressRow")
        self.prep_progress_row.setStyleSheet(
            "QWidget#prepProgressRow { background: transparent; border: none; }"
        )
        self.prep_progress_row.setFixedHeight(32)
        local_progress = QHBoxLayout(self.prep_progress_row)
        local_progress.setContentsMargins(0, 0, 0, 0)
        local_progress.setSpacing(8)
        self.prep_progress_bar = QProgressBar()
        self.prep_progress_bar.setTextVisible(False)
        self.prep_progress_label = QLabel("")
        self.prep_progress_label.setStyleSheet("color: #9aa3b2;")
        self.prep_stage_label = QLabel("")
        self.prep_stage_label.setStyleSheet("color: #9aa3b2;")
        self.prep_cancel_button = QPushButton("Annuler")
        self.prep_cancel_button.clicked.connect(self._coordinator.cancel)
        local_progress.addWidget(self.prep_progress_bar, 2)
        local_progress.addWidget(self.prep_progress_label)
        local_progress.addWidget(self.prep_stage_label, 3)
        local_progress.addWidget(self.prep_cancel_button)
        for widget in (
            self.prep_progress_bar,
            self.prep_progress_label,
            self.prep_stage_label,
            self.prep_cancel_button,
        ):
            widget.hide()
        self.prep_progress_row.hide()
        layout.addWidget(self.prep_progress_row, 3, 0, 1, 3)

        self.prep_summary_label = ClickableWrappingLabel("")
        self.prep_summary_label.setTextFormat(Qt.PlainText)
        self.prep_summary_label.setCursor(Qt.PointingHandCursor)
        self.prep_summary_label.setToolTip(
            "Cliquer pour ouvrir le dossier de préparation."
        )
        self.prep_summary_label.clicked.connect(self._open_prep_dir)
        # Liste de bilan (anomalies > 20 incluses) consultable par défilement local.
        self.prep_summary_scroll = _SummaryScrollArea(self)
        self.prep_summary_scroll.setObjectName("prepSummaryScroll")
        self.prep_summary_scroll.setWidgetResizable(True)
        self.prep_summary_scroll.setFrameShape(QFrame.NoFrame)
        self.prep_summary_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.prep_summary_scroll.setMaximumHeight(220)
        self.prep_summary_scroll.setStyleSheet(
            "QScrollArea#prepSummaryScroll { background: transparent; border: none; }"
            "QScrollArea#prepSummaryScroll > QWidget > QWidget {"
            " background: transparent; }"
        )
        summary_content = QWidget(self.prep_summary_scroll)
        summary_content.setStyleSheet("background: transparent; border: none;")
        summary_layout = QVBoxLayout(summary_content)
        summary_layout.setContentsMargins(0, 0, 0, 0)
        summary_layout.setSpacing(0)
        self.prep_summary_label.setSizePolicy(
            QSizePolicy.Expanding, QSizePolicy.Minimum
        )
        summary_layout.addWidget(self.prep_summary_label)
        self.prep_summary_scroll.setWidget(summary_content)
        self.prep_summary_label.height_changed.connect(
            self.prep_summary_scroll.set_content_height
        )
        self.prep_summary_scroll.hide()
        layout.addWidget(self.prep_summary_scroll, 4, 0, 1, 3)

        # Traçabilité directe et suite du parcours après préparation.
        self.after_prep_row = QWidget(self)
        self.after_prep_row.setStyleSheet("background: transparent; border: none;")
        after_prep_layout = QHBoxLayout(self.after_prep_row)
        after_prep_layout.setContentsMargins(0, 0, 0, 0)
        after_prep_layout.setSpacing(8)
        self.prep_mapping_label = ClickableLabel("Ouvrir rename_mapping.csv")
        self.prep_mapping_label.setTextFormat(Qt.PlainText)
        self.prep_mapping_label.setObjectName("prepMappingLink")
        self.prep_mapping_label.setStyleSheet(
            "color: #8ab4ff; background: transparent;"
        )
        self.prep_mapping_label.setCursor(Qt.PointingHandCursor)
        self.prep_mapping_label.clicked.connect(self._open_mapping_csv)
        after_prep_layout.addWidget(self.prep_mapping_label)
        after_prep_layout.addStretch(1)
        self.after_prep_row.hide()
        layout.addWidget(self.after_prep_row, 5, 0, 1, 3)

        self.rename_info_label = QLabel()
        self.rename_info_label.setTextFormat(Qt.PlainText)
        self.rename_info_label.setObjectName("renameInfoBanner")
        self.rename_info_label.setWordWrap(True)
        self.rename_info_label.setStyleSheet(
            "QLabel#renameInfoBanner { background: #12233a; border: 1px solid #2f5f9f;"
            " border-radius: 8px; padding: 8px 10px; color: #bfdbfe; }"
        )
        self.rename_info_label.hide()
        layout.addWidget(self.rename_info_label, 6, 0, 1, 3)
        self.dataset_name_edit.textChanged.connect(self._on_name_changed)
        self.start_index_spin.valueChanged.connect(self._on_start_index_changed)
        self.progress_started.connect(self._on_local_progress_started)
        self.progress_updated.connect(self._on_local_progress_updated)
        self.progress_finished.connect(self._on_local_progress_finished)
        self._update_name_preview()

    @property
    def in_precheck_flow(self) -> bool:
        """Vrai pendant l'enchaînement précontrôle → décisions → exécution."""
        return self._in_precheck_flow

    def dataset_name(self) -> str:
        return self.dataset_name_edit.text().strip()

    def set_dataset_name(self, name: str) -> None:
        self.dataset_name_edit.setText(name)

    def start_index(self) -> int:
        return int(self.start_index_spin.value())

    def _set_help_display(
        self, preview_text: str = "", color: str = "#9aa3b2"
    ) -> None:
        """Affiche la phrase d'aide puis, dans le même flux, l'aperçu éventuel."""
        if self.keep_names_checkbox.isChecked():
            base = self._PREP_HELP_KEEP_NAMES
        else:
            base = self._PREP_HELP_RENAME
        rendered = html_escape(base)
        if preview_text and not self.keep_names_checkbox.isChecked():
            rendered += (
                f' <span style="color:{color};">{html_escape(preview_text)}</span>'
            )
        self.prep_help_label.setText(rendered)

    def _kept_photos(self) -> list:
        report = self._session.report
        store = self._session.store
        if report is None or store is None:
            return []
        snapshot = store.snapshot()
        photos_by_path = {photo.relative_path: photo for photo in report.photos}
        kept: list = []
        for path, status in snapshot.items():
            if status not in (PhotoStatus.KEPT, PhotoStatus.TO_REVIEW):
                continue
            photo = photos_by_path.get(path)
            if photo is not None:
                kept.append(photo)
        kept.sort(key=lambda photo: photo.relative_path)
        return kept

    def _update_name_preview(self) -> None:
        """Aperçu dynamique du renommage et validation temps réel du nom."""
        report = self._session.report
        if report is None or self.keep_names_checkbox.isChecked():
            self._name_error = None
            self._set_help_display()
            return
        try:
            cleaned = dataset_preparer.sanitize_dataset_name(self.dataset_name())
        except PreparationRefusedError as exc:
            self._name_error = str(exc)
            self._set_help_display(
                "Nom invalide : " + self._name_error, "#ef4444"
            )
            return
        self._name_error = None
        kept = self._kept_photos()
        if not kept:
            self._set_help_display(
                "Aucune photographie conservée : la préparation sera refusée.",
                "#f0b429",
            )
            return
        prep_conf = self._session.config.get("preparation", {})
        raw_digits = prep_conf.get("minimumdigits", 2) if hasattr(prep_conf, "get") else 2
        try:
            min_digits = max(1, int(raw_digits))
        except (TypeError, ValueError):
            min_digits = 2
        count = len(kept)
        start = self.start_index()
        last_index = start + count - 1
        width = dataset_preparer.rename_numbering_width(min_digits, count, start)
        first_ext = Path(kept[0].relative_path).suffix
        last_ext = Path(kept[-1].relative_path).suffix
        first_name = f"{cleaned}_{start:0{width}d}{first_ext}"
        if count == 1:
            preview = f"Aperçu : {first_name}"
        else:
            last_name = f"{cleaned}_{last_index:0{width}d}{last_ext}"
            preview = f"Aperçu : {first_name} … {last_name}"
        self._set_help_display(preview, "#9aa3b2")

    def _on_name_changed(self, _text: str) -> None:
        self._update_name_preview()
        self.refresh_enabled()

    def _on_start_index_changed(self, _value: int) -> None:
        self._update_name_preview()

    def _on_local_progress_started(self, stage: str) -> None:
        self._local_progress_active = True
        self.prep_progress_row.show()
        self.prep_progress_bar.show()
        self.prep_progress_label.show()
        self.prep_stage_label.show()
        self.prep_cancel_button.show()
        text = str(stage or "")
        if "Précontrôle" in text:
            self.prep_progress_bar.setRange(0, 0)
            self.prep_progress_label.setText("…")
        else:
            self.prep_progress_bar.setRange(0, 1)
            self.prep_progress_bar.setValue(0)
            self.prep_progress_label.setText("0 / 0")
        self.prep_stage_label.setText(text)
        cancellable = bool(self._coordinator.can_cancel)
        self.prep_cancel_button.setEnabled(cancellable)
        self.prep_cancel_button.setToolTip(
            "" if cancellable else "Opération en cours non annulable."
        )

    def _on_local_progress_updated(
        self, done: int, total: int, label: object = None
    ) -> None:
        self.prep_progress_bar.setRange(0, max(int(total), 1))
        self.prep_progress_bar.setValue(max(0, int(done)))
        self.prep_progress_label.setText(f"{done} / {total}")
        if label:
            self.prep_stage_label.setText(str(label))

    def _on_local_progress_finished(self) -> None:
        self._local_progress_active = False
        self.prep_progress_bar.hide()
        self.prep_progress_label.hide()
        self.prep_stage_label.hide()
        self.prep_cancel_button.hide()
        self.prep_progress_row.hide()
        self.prep_progress_bar.setRange(0, 1)
        self.prep_progress_bar.setValue(0)
        self.prep_progress_label.clear()
        self.prep_stage_label.clear()

    def _set_inputs_locked(self, locked: bool) -> None:
        self._inputs_locked = bool(locked)
        self.keep_names_checkbox.setEnabled(not self._inputs_locked)
        rename_enabled = (
            not self._inputs_locked and not self.keep_names_checkbox.isChecked()
        )
        self.dataset_name_edit.setEnabled(rename_enabled)
        self.start_index_spin.setEnabled(rename_enabled)
        tooltip = (
            "Une opération est en cours : les paramètres de renommage sont verrouillés."
            if self._inputs_locked
            else ""
        )
        self.dataset_name_edit.setToolTip(tooltip)
        self.keep_names_checkbox.setToolTip(tooltip)
        if self._inputs_locked:
            spin_tooltip = tooltip + "\n" + self._START_INDEX_TOOLTIP
        elif self.keep_names_checkbox.isChecked():
            spin_tooltip = self._START_INDEX_KEEP_NAMES_TOOLTIP
        else:
            spin_tooltip = self._START_INDEX_TOOLTIP
        self.start_index_spin.setToolTip(spin_tooltip)

    def _refresh_prepare_button_text(self, busy_task: WorkerTask | None = None) -> None:
        task = busy_task if busy_task is not None else self._coordinator.active_task
        if self._in_precheck_flow:
            text = self._PREP_BUTTON_PRECHECK
        elif task is WorkerTask.PREPARATION:
            text = self._PREP_BUTTON_RUNNING
        elif self._resume_after_cancel:
            text = self._PREP_BUTTON_RESUME
        elif self.keep_names_checkbox.isChecked():
            text = self._PREP_BUTTON_KEEP_NAMES
        else:
            text = self._PREP_BUTTON_RENAME
        self.prepare_button.setText(text)

    def apply_workflow_state(self, state: WorkflowUiState) -> None:
        """Mémorise l'état dérivé (verrouillage après préparation terminée)."""
        self._workflow_state = state

    def refresh_enabled(self, busy_task: WorkerTask | None = None) -> None:
        task = busy_task if busy_task is not None else self._coordinator.active_task
        busy = (
            task is not WorkerTask.IDLE
            or self._in_precheck_flow
            or self._coordinator.is_busy
        )
        if self._session.report is None:
            enabled = False
            tooltip = "Aucune analyse disponible : lancez d'abord une analyse."
        elif self._session.analysis_stale:
            enabled = False
            tooltip = (
                "Les fichiers ont été modifiés depuis l'analyse : relancez l'analyse "
                "avant de préparer le dataset."
            )
        elif busy:
            enabled = False
            if self._in_precheck_flow:
                tooltip = "Précontrôle de la préparation en cours : attendez sa fin."
            else:
                tooltip = (
                    "Une opération est en cours : attendez sa fin avant de préparer le dataset."
                )
        elif self._workflow_state is not None and self._workflow_state.is_prepared:
            enabled = False
            tooltip = (
                self._workflow_state.prepare_tooltip
                or "Préparation déjà effectuée : consultez le bilan ci-dessous."
            )
        elif not self.keep_names_checkbox.isChecked() and self._name_error:
            enabled = False
            tooltip = "Nom de dataset invalide : " + self._name_error
        else:
            enabled = True
            tooltip = ""
        self.prepare_button.setEnabled(enabled)
        self.prepare_button.setToolTip(tooltip)
        self._set_inputs_locked(busy)
        self._refresh_prepare_button_text(busy_task=task)
        if self._local_progress_active:
            self.prep_cancel_button.setEnabled(
                bool(self._coordinator.can_cancel and task is not WorkerTask.IDLE)
            )
            self.prep_cancel_button.setToolTip(
                ""
                if self.prep_cancel_button.isEnabled()
                else "Opération en cours non annulable."
            )

    def reset(self) -> None:
        """Réinitialise le panneau, y compris ``keep_names_checkbox``."""
        self._precheck_preparer = None
        self._in_precheck_flow = False
        self._resume_after_cancel = False
        self._prep_dir_for_open = None
        self._mapping_path_for_open = None
        self._workflow_state = None
        self._on_local_progress_finished()
        self._set_inputs_locked(False)
        self.keep_names_checkbox.setChecked(False)
        self.dataset_name_edit.clear()
        self.start_index_spin.setValue(self._START_INDEX_DEFAULT)
        self.prep_summary_label.setText("")
        self.prep_summary_label.setToolTip("")
        self.prep_summary_scroll.hide()
        self.after_prep_row.hide()
        self.prep_mapping_label.setToolTip("")
        self.rename_info_label.clear()
        self.rename_info_label.hide()
        self._name_error = None
        self._set_help_display()
        self._refresh_prepare_button_text()
        self.hide()

    def _on_keep_names_toggled(self, checked: bool) -> None:
        del checked
        self._set_inputs_locked(self._inputs_locked)
        self._update_name_preview()
        self.refresh_enabled()

    def _open_prep_dir(self) -> None:
        if self._prep_dir_for_open is None:
            return
        path = self._prep_dir_for_open
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.status_message.emit(
                "Impossible d'ouvrir le dossier de préparation : " + str(path),
                None,
            )

    def _open_mapping_csv(self) -> None:
        if self._mapping_path_for_open is None:
            return
        path = self._mapping_path_for_open
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.status_message.emit(
                "Impossible d'ouvrir le journal de correspondance : " + str(path),
                None,
            )

    def _start_preparation(self) -> None:
        if (
            self._session.report is None
            or self._session.store is None
            or self._coordinator.is_busy
        ):
            return
        if self._session.analysis_stale:
            QMessageBox.warning(
                self, "Préparation refusée",
                "Les fichiers ont été modifiés depuis l'analyse (édition EXIF) : "
                "relancez l'analyse avant de préparer le dataset.",
            )
            return
        try:
            preparer = dataset_preparer.DatasetPreparer(
                self._session.config, self._session.report.source_path, self._session.report
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Préparation refusée : %s", exc)
            QMessageBox.warning(self, "Préparation refusée", str(exc))
            return
        self._start_precheck_worker(preparer)

    def _abort_precheck_flow(self) -> None:
        """Termine l'enchaînement précontrôle sans worker d'exécution lancé."""
        self._in_precheck_flow = False
        self.progress_finished.emit()
        self.decision_controls_requested.emit(True)
        self.status_counts_refresh_requested.emit()
        self.refresh_enabled()
        self.precheck_flow_finished.emit()

    def _start_precheck_worker(self, preparer: dataset_preparer.DatasetPreparer) -> None:
        """Lance la lecture/validation lourde du plan et du mapping hors UI."""
        if self._coordinator.is_busy:
            return
        self._archive_partial_details = None
        self._precheck_preparer = preparer
        self._in_precheck_flow = True
        self._set_inputs_locked(True)
        self.decision_controls_requested.emit(False)
        self.progress_started.emit("Précontrôle de la préparation…")
        self.status_message.emit("Précontrôle de la préparation en cours…", None)
        self.refresh_enabled(busy_task=WorkerTask.PREPARATION)
        worker = PreparationPrecheckWorker(preparer)
        if self._start_worker_fn is not None:
            started = self._start_worker_fn(
                worker,
                finished_slot=self._precheck_finished,
                extra_slots={},
            )
        else:
            started = self._coordinator.start(
                WorkerTask.PREPARATION,
                worker,
                self._precheck_finished,
            )
        if started is False:
            self._precheck_preparer = None
            self._abort_precheck_flow()
            self.status_message.emit(
                "Impossible de démarrer la préparation : une opération est encore active.",
                None,
            )

    def _precheck_finished(self, precheck: PreparationPrecheck | None) -> None:
        """Reçoit le précontrôle du worker et poursuit les décisions sur le thread UI."""
        self._coordinator.finish(WorkerTask.PREPARATION)
        if self._coordinator.closing:
            self._precheck_preparer = None
            self._in_precheck_flow = False
            self.progress_finished.emit()
            return
        preparer = self._precheck_preparer
        self._precheck_preparer = None
        if preparer is None or precheck is None:
            self._abort_precheck_flow()
            return
        if not precheck.can_proceed:
            if not precheck.rename_mapping_readable:
                self._abort_precheck_flow()
                QMessageBox.critical(self, "Préparation refusée", precheck.message)
                return
            choice = (
                self._precheck_dialog_hook(precheck)
                if self._precheck_dialog_hook is not None
                else self._precheck_dialog(precheck)
            )
            if choice == "cancel":
                self._abort_precheck_flow()
                return
            if choice == "resume":
                self._run_preparation_worker(preparer, resume=True)
                return
            self._run_preparation_worker(preparer, archive=True)
            return
        self._run_preparation_worker(preparer, archive=False)

    def _precheck_dialog(self, precheck: PreparationPrecheck) -> str:
        """Choix retenu : ``"resume"``, ``"archive"`` ou ``"cancel"``."""
        dialog = QDialog(self)
        dialog.setWindowTitle("Dossier de préparation existant")
        layout = QVBoxLayout(dialog)
        message_label = QLabel(precheck.message)
        message_label.setTextFormat(Qt.PlainText)
        message_label.setWordWrap(True)
        layout.addWidget(message_label)
        buttons = QDialogButtonBox()
        resume = buttons.addButton("Reprendre", QDialogButtonBox.AcceptRole)
        resume.setEnabled(precheck.resume_possible)
        if precheck.resume_possible:
            resume.setToolTip(
                "Continue les opérations interrompues lors d'une session "
                "précédente. Le tri affiché actuellement dans l'interface est ignoré"
            )
            resume_help = (
                "• Reprendre : continue les opérations interrompues à partir des fichiers "
                "« preparation_plan.json » et « rename_mapping.csv » ; le tri actuel est ignoré."
            )
        else:
            resume.setToolTip(
                "Reprise impossible : rename_mapping.csv ou preparation_plan.json "
                "est absent ou illisible. Choisissez « Archiver et recommencer » "
                "ou « Annuler »."
            )
            resume_help = (
                "• Reprendre est indisponible : rename_mapping.csv ou "
                "preparation_plan.json est absent ou illisible."
            )
        archive = buttons.addButton("Archiver et recommencer", QDialogButtonBox.ActionRole)
        archive.setToolTip(
            "Met les dossiers existants de côté sous un nom daté, puis lance une "
            "préparation neuve avec le tri actuel."
        )
        cancel = buttons.addButton("Annuler", QDialogButtonBox.RejectRole)
        help_text = (
            resume_help + "\n"
            "• Archiver et recommencer : renomme les dossiers existants avec un "
            "horodatage, puis lance une nouvelle préparation à partir de zéro.\n"
            "• Annuler : ne modifie rien."
        )
        help_label = QLabel(help_text)
        help_label.setTextFormat(Qt.PlainText)
        help_label.setWordWrap(True)
        layout.addWidget(help_label)
        layout.addWidget(buttons)
        result = {"choice": "cancel"}
        resume.clicked.connect(lambda: result.update(choice="resume"))
        archive.clicked.connect(lambda: result.update(choice="archive"))
        cancel.clicked.connect(lambda: result.update(choice="cancel"))
        buttons.rejected.connect(dialog.reject)
        buttons.accepted.connect(dialog.accept)
        resume.clicked.connect(dialog.accept)
        archive.clicked.connect(dialog.accept)
        dialog.exec()
        return result["choice"]

    def _preview_text(
        self,
        plan,
        *,
        keep_names: bool,
        start_index: int,
        moves: int,
        kept_count: int,
        duplicate_moves: int,
    ) -> str:
        """Texte de confirmation : compteurs, exemples de renommage et blocages."""
        lines: list[str] = []
        if keep_names:
            lines.append("Mode : conserver les noms d'origine (aucun renommage)")
            lines.append("Nom du projet : " + str(plan.dataset_name))
            lines.append(
                "Photos conservées (noms inchangés) : "
                + str(kept_count) + " photographie(s)"
            )
        else:
            lines.append("Nom : " + str(plan.dataset_name))
            lines.append("Renommages : " + str(kept_count) + " photographie(s)")
            if kept_count > 0:
                lines.append(
                    f"Numérotation : de {start_index} à "
                    f"{start_index + kept_count - 1}"
                )
        lines.append("Déplacements vers _Rejected/ : " + str(moves) + " fichier(s)")
        if duplicate_moves:
            lines.append("  dont doublons : " + str(duplicate_moves) + " fichier(s)")
        blocked_ops = [op for op in plan.operations if op.preflight_result != "ready"]
        lines.append("Opérations bloquées au précontrôle : " + str(len(blocked_ops)))
        for op in blocked_ops[: self._PREVIEW_BLOCKED_LIMIT]:
            detail = op.preflight_error or ""
            suffix = f" ({detail})" if detail else ""
            lines.append(
                "  • " + op.source_relative_path + " : " + op.preflight_result + suffix
            )
        if len(blocked_ops) > self._PREVIEW_BLOCKED_LIMIT:
            remaining = len(blocked_ops) - self._PREVIEW_BLOCKED_LIMIT
            lines.append(f"  … et {remaining} autre(s) opération(s) bloquée(s)")
        if not keep_names:
            renamed_ops = [
                op
                for op in plan.operations
                if op.status == "Accepted"
                and op.destination_relative_path
                and op.destination_relative_path != op.source_relative_path
                and op.preflight_result == "ready"
            ]
            if renamed_ops:
                lines.append("Exemples de renommage :")
                for op in renamed_ops[: self._PREVIEW_RENAME_LIMIT]:
                    lines.append(
                        "  • "
                        + op.source_relative_path
                        + " → "
                        + str(op.destination_relative_path)
                    )
                if len(renamed_ops) > self._PREVIEW_RENAME_LIMIT:
                    remaining = len(renamed_ops) - self._PREVIEW_RENAME_LIMIT
                    lines.append(f"  … et {remaining} autre(s) renommage(s)")
            else:
                lines.append("Exemples de renommage : aucun")
        lines.append("")
        lines.append("Confirmer la préparation ?")
        return "\n".join(lines)

    def _run_preparation_worker(
        self, preparer, resume: bool = False, archive: bool = False
    ) -> None:
        """Construit le plan et demande confirmation ; en reprise, ni plan ni aperçu."""
        if self._coordinator.is_busy:
            return
        self._archive_partial_details = None
        dataset_name = self.dataset_name_edit.text().strip()
        keep_names = self.keep_names_checkbox.isChecked()
        start_index = self.start_index()
        store = cast(DecisionStore, self._session.store)
        try:
            if resume:
                plan = None
                name = ""
                decisions = None
            else:
                preview_statuses = {
                    path: (PhotoStatus.KEPT if status == PhotoStatus.TO_REVIEW else status)
                    for path, status in store.snapshot().items()
                }
                decisions = DecisionSnapshot(preview_statuses)
                plan = preparer.build_plan(
                    dataset_name,
                    decisions,
                    keep_names=keep_names,
                    start_index=start_index,
                )
                store.materialize_implicit_kept()
                decisions = store.snapshot()
                name = plan.dataset_name
                moves = sum(1 for op in plan.operations if op.status != "Accepted")
                kept_count = len(plan.operations) - moves
                duplicate_rejected = self._session.duplicates.rejected
                duplicate_moves = sum(
                    1
                    for op in plan.operations
                    if op.status != "Accepted"
                    and getattr(op, "source_relative_path", "") in duplicate_rejected
                )
                preview = self._preview_text(
                    plan,
                    keep_names=keep_names,
                    start_index=start_index,
                    moves=moves,
                    kept_count=kept_count,
                    duplicate_moves=duplicate_moves,
                )
                answer = QMessageBox.question(self, "Aperçu de la préparation", preview)
                if answer != QMessageBox.Yes:
                    self._abort_precheck_flow()
                    return
            worker = PreparationWorker(
                preparer, plan=plan, resume=resume, archive=archive,
                dataset_name=name, decisions=decisions, keep_names=keep_names,
                start_index=start_index,
            )
        except RenamingConflictError as exc:
            LOGGER.warning("Préparation refusée : %s", exc)
            QMessageBox.warning(self, "Préparation refusée", conflicts_message(exc))
            self._abort_precheck_flow()
            return
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Préparation refusée : %s", exc)
            QMessageBox.warning(self, "Préparation refusée", str(exc))
            self._abort_precheck_flow()
            return
        self.prepare_button.setEnabled(False)
        self.decision_controls_requested.emit(False)
        self.progress_started.emit("Préparation en cours…")
        extra_slots = {
            "preparation_progress": self.progress_updated.emit,
            "preparation_file_processed": lambda *_a: None,
            "archive_partial_details": self._on_archive_partial_details,
            "cancelled": self._preparation_cancelled,
        }
        if self._start_worker_fn is not None:
            started = self._start_worker_fn(
                worker,
                finished_slot=self._preparation_finished,
                extra_slots=extra_slots,
            )
        else:
            started = self._coordinator.start(
                WorkerTask.PREPARATION,
                worker,
                self._preparation_finished,
                slots=extra_slots,
            )
        if started is False:
            self._abort_precheck_flow()
            self.status_message.emit(
                "Impossible de démarrer la préparation : une opération est encore active.",
                None,
            )
            return
        self._in_precheck_flow = False
        self._refresh_prepare_button_text()

    def _on_archive_partial_details(self, details: dict[str, object]) -> None:
        self._archive_partial_details = dict(details)

    def _show_preparation_error_dialog(
        self, message: str, archive_details: dict[str, object] | None = None
    ) -> None:
        if archive_details is not None:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Critical)
            box.setWindowTitle("Préparation en échec")
            box.setTextFormat(Qt.PlainText)
            box.setText(message)
            box.setInformativeText(
                "L'archivage est partiel et certains dossiers peuvent nécessiter "
                "une récupération manuelle. Les chemins prévus, réalisés et les "
                "échecs de restauration sont listés dans les détails."
            )
            box.setDetailedText(format_archive_partial_details(archive_details))
            box.exec()
            return
        if not is_archive_permission_error(message):
            QMessageBox.critical(self, "Préparation en échec", message)
            return

        src, dst = extract_archive_paths(message)
        folder_name = folder_display_name(src)
        target_label = f"« {folder_name} »" if folder_name else "de préparation existant"

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Critical)
        box.setWindowTitle("Préparation en échec")
        box.setTextFormat(Qt.PlainText)
        box.setText(
            f"Impossible d'archiver l'ancien dossier {target_label} : "
            "l'accès a été refusé par le système.\n\n"
            "La préparation a été annulée ; vos photographies et dossiers "
            "existants n'ont pas été modifiés."
        )
        box.setInformativeText(
            "Un fichier ou un sous-dossier est probablement encore ouvert dans un "
            "autre programme, ou vous ne disposez pas des droits nécessaires.\n\n"
            "Que faire :\n"
            "• Fermez toute fenêtre ou fichier ouvert dans ce dossier "
            "(Explorateur Windows, Excel, navigateur web, terminal, Metashape…).\n"
            "• Vérifiez qu'un outil de synchronisation (ex. OneDrive) ou votre "
            "antivirus ne verrouille pas le dossier, et que vous disposez des "
            "droits d'écriture.\n"
            "• Relancez ensuite « Archiver et recommencer »."
        )
        details: list[str] = []
        if src:
            details.append(f"Dossier concerné : {src}")
        if dst:
            details.append(f"Archive prévue : {dst}")
        if "rollback réussi" in message.lower():
            details.append("État : archivage annulé et restauré (rollback réussi)")
        clean_message = message.replace("\\\\", "\\")
        details.append(f"Message complet : {clean_message}")
        box.setDetailedText("\n".join(details))
        box.exec()

    def _preparation_cancelled(self) -> None:
        self._coordinator.finish(WorkerTask.PREPARATION)
        self.progress_finished.emit()
        archive_details = self._archive_partial_details
        self._archive_partial_details = None
        if self._coordinator.closing:
            return
        self._in_precheck_flow = False
        self.decision_controls_requested.emit(True)
        self.status_counts_refresh_requested.emit()
        self._set_inputs_locked(False)
        self.refresh_enabled()
        if self._coordinator.fatal_error:
            fatal_message = self._coordinator.fatal_error
            if archive_details is not None:
                formatted = format_archive_partial_details(archive_details)
                if self._error_dialog_hook is not None:
                    self._error_dialog_hook(fatal_message + "\n\n" + formatted)
                else:
                    self._show_preparation_error_dialog(
                        fatal_message, archive_details=archive_details
                    )
            elif self._error_dialog_hook is not None:
                self._error_dialog_hook(fatal_message)
            else:
                self._show_preparation_error_dialog(fatal_message)

    def _preparation_finished(self, summary) -> None:
        self._coordinator.finish(WorkerTask.PREPARATION)
        self.progress_finished.emit()
        if self._coordinator.closing:
            return
        self.decision_controls_requested.emit(True)
        # Le résumé fait foi : une annulation après la dernière opération
        # n'a rien interrompu (le Worker n'émet alors pas ``cancelled``).
        cancelled = getattr(summary, "is_cancelled", self._coordinator.cancel_requested)
        self.preparation_summary_ready.emit(summary)

        if cancelled:
            state = "interrompue"
        elif summary.is_resume:
            state = "reprise"
        else:
            state = "terminée"
        head = "Préparation " + state + " : "
        head += str(summary.renamed_count) + " renommée(s), "
        head += str(summary.moved_count) + " déplacée(s), "
        head += str(summary.failed_count) + " échec(s), "
        head += str(summary.skipped_count) + " ignorée(s)."
        already_done_count = sum(
            1 for op in summary.operations if op.operation_result == "skipped_already_done"
        )
        lines = [head]
        if summary.renamed_count == 0 and already_done_count > 0:
            lines.append(
                f"Noms d'origine conservés : {already_done_count} photographie(s)."
            )
        if summary.archived_dirs:
            lines.append("Dossiers archivés : " + ", ".join(n + "/" for n in summary.archived_dirs))
        anomalies = summary.anomaly_operations()
        if anomalies:
            lines.append("Opérations à examiner :")
            for op in anomalies[: self._ANOMALY_DISPLAY_LIMIT]:
                lines.append("  • " + op.source_relative_path + " : " + op.operation_result
                             + " (" + op.operation_error + ")")
            if len(anomalies) > self._ANOMALY_DISPLAY_LIMIT:
                remaining = len(anomalies) - self._ANOMALY_DISPLAY_LIMIT
                lines.append(
                    f"  … et {remaining} autre(s) opération(s) à examiner"
                )
        prep_dir = Path(summary.prep_dir)
        mapping_path = prep_dir / dataset_preparer.MAPPING_FILENAME
        lines.append("Traçabilité : " + str(prep_dir))
        self._prep_dir_for_open = prep_dir
        self._mapping_path_for_open = mapping_path
        self._in_precheck_flow = False
        self._resume_after_cancel = bool(cancelled)
        self._set_inputs_locked(False)
        self.refresh_enabled()
        self.prep_summary_label.setText("\n".join(lines))
        self.prep_summary_label.setToolTip(
            "Cliquer pour ouvrir le dossier de préparation : " + str(prep_dir)
        )
        self.prep_mapping_label.setToolTip(
            "Ouvrir le journal de correspondance : " + str(mapping_path)
        )
        self.prep_mapping_label.show()
        self.after_prep_row.show()
        self.prep_summary_scroll.show()
        self.prep_summary_scroll.verticalScrollBar().setValue(0)
        if summary.renamed_count > 0:
            self.rename_info_label.setText(
                "Les fichiers ont été renommés sur le disque. Les résultats affichés "
                "conservent les noms de l'analyse d'origine ; relancez une analyse "
                "pour afficher les noms courants."
            )
            self.rename_info_label.show()
        else:
            self.rename_info_label.hide()

        if cancelled:
            status = (
                "Préparation interrompue : les opérations effectuées sont consignées "
                "dans rename_mapping.csv (reprise possible)."
            )
            if summary.failed_count or anomalies:
                status += (
                    f" {summary.failed_count} échec(s), {len(anomalies)} "
                    "anomalie(s) à examiner."
                )
            self.status_message.emit(status, None)
            self.preparation_completed.emit(summary, True)
            return

        label = (
            "Préparation (déplacement des rejets, noms conservés)"
            if summary.renamed_count == 0 and already_done_count > 0
            else "Préparation (renommage et déplacement)"
        )
        if summary.failed_count or anomalies:
            self.status_message.emit(
                f"{label} terminée avec des anomalies : {summary.failed_count} échec(s), "
                f"{len(anomalies)} opération(s) à examiner. Consultez le bilan.",
                None,
            )
        else:
            self.status_message.emit(f"{label} terminée.", None)
        self.preparation_completed.emit(summary, False)