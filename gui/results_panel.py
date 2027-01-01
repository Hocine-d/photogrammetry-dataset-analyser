"""Espace Explorer & Trier — résultats (tableau, galerie, frise, carte GPS, profil, détail)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import replace

from PySide6.QtCore import QItemSelectionModel, QPointF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPolygonF
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core.duplicates import DuplicatePlan
from core.models import DatasetReport, PhotoStatus
from gui.duplicate_resolver import apply_duplicate_plan as apply_duplicates_to_views
from gui.gps_map_view import PhotoGpsMapView
from gui.photo_detail import EMPTY_MESSAGE, build_detail_html
from gui.profile_view import ProfileView
from gui.results_view import (
    FilterBar,
    PhotoFilterProxy,
    PhotoGalleryView,
    PhotoTableModel,
    PhotoTableView,
    RejectColumnDelegate,
)
from gui.session import Session
from gui.timeline_view import PhotoTimelineView
from gui.ui_helpers import accent
from gui.worker_runner import WorkerCoordinator, WorkerTask
from gui.workflow_state import (
    LOCK_REASON_DUPLICATES,
    LOCK_REASON_PREPARED,
    LOCK_REASON_STALE,
    WorkflowUiState,
    lock_reason_tooltip,
)
from rules.profile import DEFAULT_FOCAL_ROUNDING_MM, KIND_FILTER_LABELS, build_groups

# Redimensionnement horizontal de la zone vues / panneau de détail.
_DETAIL_MIN_WIDTH = 260
_MAIN_VIEW_MIN_WIDTH = 420
_DETAIL_MAX_RATIO = 0.45
_DETAIL_DEFAULT_RATIO = 0.25
_DETAIL_SPLITTER_HANDLE_WIDTH = 6
_DETAIL_SPLITTER_MIN_WIDTH = (
    _DETAIL_MIN_WIDTH + _MAIN_VIEW_MIN_WIDTH + _DETAIL_SPLITTER_HANDLE_WIDTH
)


class _DetailSplitter(QSplitter):
    """QSplitter horizontal signalant ses redimensionnements à ``ResultsPanel``."""

    resized = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(Qt.Horizontal, parent)
        self.setChildrenCollapsible(False)
        self.setHandleWidth(_DETAIL_SPLITTER_HANDLE_WIDTH)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.resized.emit()


class _DetailToggleButton(QPushButton):
    """Rail vertical à triangle pour replier/déplier le panneau de détail."""

    _WIDTH = 22
    _TRIANGLE_HALF_WIDTH = 4.0
    _TRIANGLE_HALF_HEIGHT = 5.0
    _TRIANGLE_IDLE = QColor("#9aa3b2")
    _TRIANGLE_HOVER = QColor("#e8eaf0")
    _TRIANGLE_DISABLED = QColor("#4b5563")

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("detailToggleButton")
        self.setFixedWidth(self._WIDTH)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self._collapsed = False
        self.set_collapsed(False)

    @property
    def collapsed(self) -> bool:
        return self._collapsed

    def set_collapsed(self, collapsed: bool) -> None:
        self._collapsed = bool(collapsed)
        text = (
            "Déplier le panneau de détail"
            if self._collapsed
            else "Replier le panneau de détail"
        )
        self.setToolTip(text)
        self.setAccessibleName(text)
        self.update()

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(Qt.NoPen)
        if not self.isEnabled():
            brush = self._TRIANGLE_DISABLED
        elif self.underMouse():
            brush = self._TRIANGLE_HOVER
        else:
            brush = self._TRIANGLE_IDLE
        painter.setBrush(brush)
        center_x = float(self.width()) / 2.0
        center_y = float(self.height()) / 2.0
        half_w = self._TRIANGLE_HALF_WIDTH
        half_h = self._TRIANGLE_HALF_HEIGHT
        if self._collapsed:
            # Triangle tourné vers la gauche : déplier le panneau.
            points = (
                QPointF(center_x + half_w, center_y - half_h),
                QPointF(center_x - half_w, center_y),
                QPointF(center_x + half_w, center_y + half_h),
            )
        else:
            # Triangle tourné vers la droite : replier le panneau.
            points = (
                QPointF(center_x - half_w, center_y - half_h),
                QPointF(center_x + half_w, center_y),
                QPointF(center_x - half_w, center_y + half_h),
            )
        painter.drawPolygon(QPolygonF(points))


class _ElidedLabel(QLabel):
    """Label sur une ligne, tronqué par « … » quand la largeur disponible manque."""

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setMinimumWidth(0)

    def minimumSizeHint(self) -> QSize:
        return QSize(0, super().minimumSizeHint().height())

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setPen(self.palette().color(self.foregroundRole()))
        rect = self.contentsRect()
        text = self.fontMetrics().elidedText(self.text(), Qt.ElideRight, rect.width())
        painter.drawText(rect, int(self.alignment()), text)


class ResultsPanel(QGroupBox):
    """Panneau de l'espace 2 « Explorer et trier » : filtres, 5 vues, détail et rejets."""

    status_summary_changed = Signal(str)
    status_message = Signal(str, object)
    prepare_dataset_requested = Signal()

    def __init__(
        self,
        session: Session,
        coordinator: WorkerCoordinator,
        parent=None,
        *,
        selected_paths_override: Callable[[], list[str] | None] | None = None,
    ) -> None:
        super().__init__("Résultats : explorer, filtrer et trier", parent)
        self.setObjectName("resultsPanel")
        self._session = session
        self._coordinator = coordinator
        self._selected_paths_override = selected_paths_override
        self._profile_groups: dict = {}
        self._focal_rounding = DEFAULT_FOCAL_ROUNDING_MM
        self._workflow_lock_reason: str | None = None
        self._decision_controls_enabled = True
        self._worker_active = False
        # Sélection partagée par les 4 vues : liste ordonnée de chemins + ancre
        # (photo principale affichée dans le détail, dernière ajoutée/cliquée).
        self._shared_selection: list[str] = []
        self._selection_anchor: str | None = None
        self._syncing_selection = False
        self._selection_change_suspended = False
        self.hide()

        layout = QVBoxLayout(self)
        # Marges/espacements resserrés (4 px) et padding vertical de la QGroupBox
        # réduit via QGroupBox#resultsPanel pour tenir sans scroll vertical dans
        # l'espace Explorer sur les écrans 768 px (plancher 540 px).
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)
        self.filter_bar = FilterBar()
        layout.addWidget(self.filter_bar)
        self.readonly_banner_label = QLabel("")
        self.readonly_banner_label.setObjectName("readonlyBanner")
        self.readonly_banner_label.setWordWrap(True)
        self.readonly_banner_label.setStyleSheet(
            "QLabel#readonlyBanner { background: #3a2c14; color: #fbbf24;"
            " border: 1px solid #6b4e16; border-radius: 8px; padding: 8px; }"
        )
        self.readonly_banner_label.hide()
        layout.addWidget(self.readonly_banner_label)

        view_row = QHBoxLayout()
        self.table_view_button = QPushButton("Tableau")
        self.table_view_button.setCheckable(True)
        self.table_view_button.setChecked(True)
        self.table_view_button.clicked.connect(self._show_table_view)
        self.gallery_view_button = QPushButton("Galerie")
        self.gallery_view_button.setCheckable(True)
        self.gallery_view_button.clicked.connect(self._show_gallery_view)
        self.timeline_view_button = QPushButton("Frise temporelle")
        self.timeline_view_button.setCheckable(True)
        self.timeline_view_button.clicked.connect(self._show_timeline_view)
        self.gps_view_button = QPushButton("Carte GPS")
        self.gps_view_button.setCheckable(True)
        self.gps_view_button.clicked.connect(self._show_gps_view)
        self.profile_view_button = QPushButton("Profil dataset")
        self.profile_view_button.setCheckable(True)
        self.profile_view_button.clicked.connect(self._show_profile_view)
        view_row.addWidget(self.table_view_button)
        view_row.addWidget(self.gallery_view_button)
        view_row.addWidget(self.timeline_view_button)
        view_row.addWidget(self.gps_view_button)
        view_row.addWidget(self.profile_view_button)
        # Pastille du filtre de groupe (vue Profil ou tableau de bord).
        self.group_chip = QPushButton()
        self.group_chip.setObjectName("groupChip")
        self.group_chip.setCursor(Qt.PointingHandCursor)
        self.group_chip.setToolTip("Retirer ce filtre")
        self.group_chip.setStyleSheet(
            "QPushButton#groupChip { border: 1px solid palette(highlight); border-radius: 12px;"
            " padding: 3px 12px; }"
        )
        self.group_chip.clicked.connect(self._clear_group_filter)
        self.group_chip.hide()
        view_row.addSpacing(12)
        view_row.addWidget(self.group_chip)
        view_row.addStretch(1)
        self.view_count_label = QLabel("")
        self.view_count_label.setObjectName("viewCount")
        self.view_count_label.setStyleSheet("color: #9aa3b2;")
        view_row.addWidget(self.view_count_label)
        layout.addLayout(view_row)

        self.model = PhotoTableModel(self)
        self.proxy = PhotoFilterProxy(self)
        self.proxy.setSourceModel(self.model)

        self.table = PhotoTableView()
        self.table.setModel(self.proxy)
        self.table.setSortingEnabled(True)
        initial_sort_column = self.model.initial_sort_column()
        if initial_sort_column is not None:
            self.table.sortByColumn(initial_sort_column, Qt.AscendingOrder)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().hide()
        for column_index, column in enumerate(self.model.columns):
            if column.width is not None:
                self.table.setColumnWidth(column_index, column.width)
        self.table.horizontalHeader().setStretchLastSection(True)
        self._reject_delegate = RejectColumnDelegate(self.table)
        reject_column = self.model.column_index("reject")
        if reject_column is not None:
            self.table.setItemDelegateForColumn(reject_column, self._reject_delegate)
        self.table.rejectionRequested.connect(self._set_rejection)
        self.table.showInGalleryRequested.connect(self._show_photo_in_gallery)
        self.table.showInTimelineRequested.connect(self._show_photo_in_timeline)
        self.table.showInGpsMapRequested.connect(self._show_photo_in_gps_map)

        self.gallery = PhotoGalleryView()
        self.gallery.setModel(self.proxy)
        self.gallery.showInTableRequested.connect(self._show_photo_in_table)
        self.gallery.showInTimelineRequested.connect(self._show_photo_in_timeline)
        self.gallery.showInGpsMapRequested.connect(self._show_photo_in_gps_map)
        self.gallery.selectionChanged.connect(
            lambda paths: self._on_view_selection_changed(paths, source=self.gallery)
        )
        self.gallery.rejectionRequested.connect(self._set_rejection)

        self.timeline = PhotoTimelineView()
        self.timeline.set_model(self.proxy)
        self.timeline.set_shared_selection(True)
        self.timeline.selectionChanged.connect(
            lambda paths: self._on_view_selection_changed(paths, source=self.timeline)
        )
        self.timeline.hide_rejected_check.toggled.connect(
            lambda _checked: self._sync_selection_to_views()
        )
        self.timeline.rejectionRequested.connect(self._set_rejection)
        self.timeline.showInTableRequested.connect(self._show_photo_in_table)
        self.timeline.showInGalleryRequested.connect(self._show_photo_in_gallery)
        self.timeline.showInGpsMapRequested.connect(self._show_photo_in_gps_map)

        self.gps_map = PhotoGpsMapView()
        self.gps_map.set_model(self.proxy)
        self.gps_map.selectionChanged.connect(
            lambda paths: self._on_view_selection_changed(paths, source=self.gps_map)
        )
        self.gps_map.rejectionRequested.connect(self._set_rejection)
        self.gps_map.showInTableRequested.connect(self._show_photo_in_table)
        self.gps_map.showInGalleryRequested.connect(self._show_photo_in_gallery)
        self.gps_map.showInTimelineRequested.connect(self._show_photo_in_timeline)
        self.gps_map.statusMessage.connect(
            lambda message: self.status_message.emit(message, None)
        )

        self.view_stack = QStackedWidget()
        self.view_stack.addWidget(self.table)
        self.view_stack.addWidget(self.gallery)
        self.view_stack.addWidget(self.timeline)
        self.profile_view = ProfileView()
        self.profile_view.group_requested.connect(self._apply_group_filter)
        self.view_stack.addWidget(self.profile_view)
        self.view_stack.addWidget(self.gps_map)
        self.view_stack.setMinimumHeight(260)
        self.view_stack.setMinimumWidth(_MAIN_VIEW_MIN_WIDTH)
        self.view_stack.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)

        self.detail_label = QLabel(EMPTY_MESSAGE)
        self.detail_label.setObjectName("detailPanel")
        self.detail_label.setAlignment(Qt.AlignTop)
        self.detail_label.setWordWrap(True)
        self.detail_label.setTextFormat(Qt.RichText)
        self.detail_label.setTextInteractionFlags(
            Qt.TextSelectableByMouse | Qt.LinksAccessibleByMouse
        )
        self.detail_label.setOpenExternalLinks(False)
        self.detail_scroll = QScrollArea()
        self.detail_scroll.setObjectName("detailScroll")
        self.detail_scroll.setWidgetResizable(True)
        self.detail_scroll.setFrameShape(QFrame.NoFrame)
        self.detail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.detail_scroll.setWidget(self.detail_label)
        self.detail_scroll.setMinimumWidth(_DETAIL_MIN_WIDTH)

        self.detail_splitter = _DetailSplitter()
        self.detail_splitter.setObjectName("detailSplitter")
        self.detail_splitter.setMinimumWidth(_DETAIL_SPLITTER_MIN_WIDTH)
        self.detail_splitter.addWidget(self.view_stack)
        self.detail_splitter.addWidget(self.detail_scroll)
        self.detail_splitter.setStretchFactor(0, 3)
        self.detail_splitter.setStretchFactor(1, 1)
        self._detail_sizes_initialized = False
        self._updating_detail_limits = False
        self._detail_collapsed = False
        self._detail_forced_collapsed = False
        self._detail_width_before_collapse: int | None = None
        self._last_detail_path: str | None = None
        self.detail_splitter.resized.connect(self._update_detail_limits)
        self.detail_toggle_button = _DetailToggleButton()
        self.detail_toggle_button.clicked.connect(self._toggle_detail_collapsed)
        detail_row = QHBoxLayout()
        detail_row.setContentsMargins(0, 0, 0, 0)
        detail_row.setSpacing(4)
        detail_row.addWidget(self.detail_splitter, 1)
        detail_row.addWidget(self.detail_toggle_button)
        layout.addLayout(detail_row, 1)

        actions = QHBoxLayout()
        self.reject_all_button = QPushButton("Rejeter toutes les photos")
        self.reject_all_button.clicked.connect(self._reject_all)
        self.reject_filtered_button = QPushButton("Rejeter la vue filtrée")
        self.reject_filtered_button.clicked.connect(self._reject_filtered)
        self.clear_rejections_button = QPushButton("Effacer les rejets")
        self.clear_rejections_button.clicked.connect(self._clear_rejections)
        for button in (
            self.reject_all_button,
            self.reject_filtered_button,
            self.clear_rejections_button,
        ):
            actions.addWidget(button)
        self.reject_disk_hint_label = _ElidedLabel(
            "Les rejets ne sont appliqués sur le disque qu'à l\u2019étape "
            "\u201c3. Appliquer les rejets et renommer\u201d.",
            self,
        )
        self.reject_disk_hint_label.setObjectName("rejectDiskHint")
        self.reject_disk_hint_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        # Décalage visuel de 13 px vers la droite par rapport au 3e bouton de rejet.
        self.reject_disk_hint_label.setContentsMargins(13, 0, 0, 0)
        self.reject_disk_hint_label.setToolTip(self.reject_disk_hint_label.text())
        self.reject_disk_hint_label.setStyleSheet(
            "color: #9aa3b2; background: transparent; font-size: 12px;"
        )
        actions.addWidget(self.reject_disk_hint_label, 1)
        self.prepare_dataset_button = accent(
            QPushButton("Passer aux rejets et au renommage →")
        )
        self.prepare_dataset_button.clicked.connect(self.prepare_dataset_requested.emit)
        actions.addWidget(self.prepare_dataset_button)
        layout.addLayout(actions)

        self.table.selectionChanged.connect(
            lambda paths: self._on_view_selection_changed(paths, source=self.table)
        )
        self.model.rejectionToggled.connect(self._on_model_rejection_toggled)
        for combo, name in (
            (self.filter_bar.rule, "rule_filter"),
            (self.filter_bar.severity, "severity_filter"),
            (self.filter_bar.camera, "camera_filter"),
            (self.filter_bar.focal, "focal_filter"),
            (self.filter_bar.orientation, "orientation_filter"),
            (self.filter_bar.gps, "gps_filter"),
            (self.filter_bar.status, "status_filter"),
        ):
            combo.currentIndexChanged.connect(
                lambda _index, combo=combo, name=name: self._set_proxy_filter(
                    name, combo.currentData() or ""
                )
            )
        # Le bouton « Rejeter la vue filtrée » dépend de la règle sélectionnée
        # (la vue « Doublons résolus » est protégée du rejet en lot).
        self.filter_bar.rule.currentIndexChanged.connect(
            lambda _index: self._refresh_view_count()
        )
        self.filter_bar.search.textChanged.connect(
            lambda text: self._set_proxy_filter("search_filter", text)
        )
        self.model.dataChanged.connect(self._on_model_data_changed)
        for signal in (
            self.proxy.modelReset,
            self.proxy.layoutChanged,
            self.proxy.rowsInserted,
            self.proxy.rowsRemoved,
        ):
            signal.connect(lambda *_args: self._refresh_view_count())
        self.view_stack.currentChanged.connect(lambda _index: self._refresh_view_count())

    # ------------------------------------------------------- vues / détail
    def _available_detail_width(self) -> int:
        return self.detail_splitter.width() - _DETAIL_SPLITTER_HANDLE_WIDTH

    @staticmethod
    def _max_detail_width(available: int) -> int:
        return max(
            _DETAIL_MIN_WIDTH,
            min(
                int(available * _DETAIL_MAX_RATIO),
                available - _MAIN_VIEW_MIN_WIDTH,
            ),
        )

    def _clamp_detail_width(self, width: int, available: int) -> int:
        max_detail = self._max_detail_width(available)
        return max(_DETAIL_MIN_WIDTH, min(int(width), max_detail))

    @property
    def detail_collapsed(self) -> bool:
        return self._detail_collapsed or self._detail_forced_collapsed

    def _save_detail_width_if_open(self) -> None:
        sizes = self.detail_splitter.sizes()
        if len(sizes) == 2 and sizes[1] >= _DETAIL_MIN_WIDTH:
            self._detail_width_before_collapse = int(sizes[1])

    def _restore_detail_panel(self) -> None:
        self.detail_toggle_button.set_collapsed(False)
        self.detail_splitter.setMinimumWidth(_DETAIL_SPLITTER_MIN_WIDTH)
        self.detail_scroll.show()
        available = self._available_detail_width()
        if available < _DETAIL_MIN_WIDTH + _MAIN_VIEW_MIN_WIDTH:
            self._detail_sizes_initialized = False
            return
        target = self._detail_width_before_collapse
        if target is None:
            target = round(available * _DETAIL_DEFAULT_RATIO)
        self._updating_detail_limits = True
        try:
            self.detail_scroll.setMaximumWidth(self._max_detail_width(available))
            self._detail_sizes_initialized = True
            detail = self._clamp_detail_width(target, available)
            self.detail_splitter.setSizes([available - detail, detail])
        finally:
            self._updating_detail_limits = False

    def _sync_detail_for_active_view(self) -> bool:
        """Replie et verrouille le détail sur « Profil », puis restaure l'état."""
        is_profile = self.view_stack.currentWidget() is self.profile_view
        if is_profile:
            if not self._detail_forced_collapsed:
                if not self._detail_collapsed:
                    self._save_detail_width_if_open()
                self._detail_forced_collapsed = True
                self.detail_scroll.hide()
                self.detail_splitter.setMinimumWidth(_MAIN_VIEW_MIN_WIDTH)
            self.detail_toggle_button.set_collapsed(True)
            self.detail_toggle_button.setEnabled(False)
            self.detail_toggle_button.setCursor(Qt.ArrowCursor)
            msg = "Le panneau de détail est masqué dans la vue « Profil dataset »."
            self.detail_toggle_button.setToolTip(msg)
            self.detail_toggle_button.setAccessibleName(msg)
            return True
        if self._detail_forced_collapsed:
            self._detail_forced_collapsed = False
            self.detail_toggle_button.setEnabled(True)
            self.detail_toggle_button.setCursor(Qt.PointingHandCursor)
            if self._detail_collapsed:
                self.detail_toggle_button.set_collapsed(True)
            else:
                self._restore_detail_panel()
        return False

    def _update_detail_limits(self) -> None:
        """Borne la largeur du panneau de détail et applique le ratio initial.

        Limites : détail >= 260 px, vues >= 420 px, détail <= 45 % de la largeur
        utile. Le plafond est recalculé à chaque redimensionnement du splitter,
        y compris pendant le repli (sans réafficher le détail).
        """
        if self._updating_detail_limits:
            return
        available = self._available_detail_width()
        if available <= 0:
            return
        max_detail = self._max_detail_width(available)
        self._updating_detail_limits = True
        try:
            self.detail_scroll.setMaximumWidth(max_detail)
            if self._detail_collapsed or self._detail_forced_collapsed:
                return
            if not self._detail_sizes_initialized:
                if available < _DETAIL_MIN_WIDTH + _MAIN_VIEW_MIN_WIDTH:
                    return
                self._detail_sizes_initialized = True
                target = self._detail_width_before_collapse
                if target is None:
                    target = round(available * _DETAIL_DEFAULT_RATIO)
                detail = self._clamp_detail_width(target, available)
                self.detail_splitter.setSizes([available - detail, detail])
                return
            sizes = self.detail_splitter.sizes()
            if len(sizes) == 2 and sizes[1] > max_detail:
                self.detail_splitter.setSizes(
                    [available - max_detail, max_detail]
                )
        finally:
            self._updating_detail_limits = False

    def _toggle_detail_collapsed(self) -> None:
        if self._detail_forced_collapsed:
            return
        self.set_detail_collapsed(not self._detail_collapsed)

    def set_detail_collapsed(self, collapsed: bool) -> None:
        """Replie complètement le détail vers la droite ou le restaure."""
        collapsed = bool(collapsed)
        if self._detail_forced_collapsed:
            # En vue « Profil », mémorise l'état souhaité pour le retour.
            self._detail_collapsed = collapsed
            return
        if collapsed == self._detail_collapsed:
            self.detail_toggle_button.set_collapsed(collapsed)
            return
        if collapsed:
            self._save_detail_width_if_open()
            self._detail_collapsed = True
            self.detail_toggle_button.set_collapsed(True)
            self.detail_scroll.hide()
            self.detail_splitter.setMinimumWidth(_MAIN_VIEW_MIN_WIDTH)
            return
        self._detail_collapsed = False
        self._restore_detail_panel()

    # ------------------------------------------------------- API publique
    def begin_report(self, report: DatasetReport) -> None:
        """Installe le rapport brut avant la résolution des doublons."""
        self._shared_selection = []
        self._selection_anchor = None
        self._last_detail_path = None
        with self._selection_guard():
            self.gps_map.clear()
            self.model.set_report(report)
            self.gps_map.set_report(report)
            self.timeline.apply_default_session_gap(report.photos)
        rounding = report.analysis_config.get("analysis", {}).get(
            "focal_group_rounding_mm", DEFAULT_FOCAL_ROUNDING_MM
        )
        self.proxy.focal_rounding_mm = rounding
        self._focal_rounding = rounding
        self._clear_group_filter()
        self._sync_selection_to_views()

    def apply_duplicate_plan(self, plan: DuplicatePlan) -> None:
        """Applique le plan de doublons sur le store, le modèle et le proxy."""
        if self._session.store is None:
            return
        with self._selection_guard():
            apply_duplicates_to_views(plan, self._session.store, self.model, self.proxy)
        self._sync_selection_to_views()

    def finish_report(self, report: DatasetReport, visible_photos: tuple) -> None:
        """Peuple Profil, filtres, galerie, carte GPS, puis rafraîchit les compteurs."""
        groups = build_groups(visible_photos, self._focal_rounding)
        self._profile_groups = {
            kind: {g.key: g for g in found} for kind, found in groups.items()
        }
        self.profile_view.set_report(
            replace(report, photos=tuple(visible_photos)), self._focal_rounding, groups
        )
        self.filter_bar.populate(
            visible_photos,
            findings=report.findings,
            hidden_paths=self._session.duplicates.rejected,
            duplicate_resolved=self._session.duplicates.resolved,
        )
        self.gallery.set_source_path(report.source_path)
        self.table.set_source_path(report.source_path)
        self.gps_map.set_source_path(report.source_path)
        self.timeline.set_source_path(report.source_path)
        self.gps_map.fit_view()
        self.show()
        self.refresh_status_counts()
        self._refresh_view_count()

    def apply_preparation_summary(self, summary) -> None:
        """Resynchronise (en reprise) puis met à jour les overrides de vignettes."""
        store = self._session.store
        if summary.is_resume and store is not None:
            resync: dict[str, str] = {}
            for op in summary.operations:
                if op.source_relative_path not in self._session.photos_by_path:
                    continue
                if op.status == "Rejected":
                    store.set_status([op.source_relative_path], PhotoStatus.REJECTED)
                    resync[op.source_relative_path] = PhotoStatus.REJECTED.value
                elif op.status == "Accepted":
                    store.set_status([op.source_relative_path], PhotoStatus.KEPT)
                    resync[op.source_relative_path] = PhotoStatus.KEPT.value
            if resync:
                with self._selection_guard():
                    self.model.set_status_codes(resync)
        self.refresh_status_counts()
        self._sync_selection_to_views()

        verified = ("renamed", "moved", "skipped_already_done")
        overrides = {
            op.source_relative_path: op.destination_relative_path
            for op in summary.operations
            if op.destination_relative_path and op.operation_result in verified
        }
        self.gallery.set_path_overrides(overrides)
        self.table.set_path_overrides(overrides)

    def _is_workflow_read_only(self) -> bool:
        return self._workflow_lock_reason in (LOCK_REASON_PREPARED, LOCK_REASON_STALE)

    def _rejections_blocked(self) -> bool:
        return (
            self._is_preparation_running()
            or self._worker_active
            or self._is_workflow_read_only()
        )

    def _duplicate_view_active(self) -> bool:
        return (
            self._session.duplicates.resolved
            and self.filter_bar.rule.currentData() == "duplicate_exact"
        )

    def _effective_lock_reason(self, duplicate_view: bool) -> str | None:
        if self._workflow_lock_reason in (LOCK_REASON_PREPARED, LOCK_REASON_STALE):
            return self._workflow_lock_reason
        if duplicate_view:
            return LOCK_REASON_DUPLICATES
        return None

    def apply_workflow_state(self, state: WorkflowUiState) -> None:
        """Applique le verrouillage lecture seule (préparé/obsolète) et sa bannière."""
        self._workflow_lock_reason = (
            state.explorer_lock_reason if state.explorer_read_only else None
        )
        self._worker_active = bool(state.worker_active)
        banner = state.explorer_banner if state.explorer_read_only else ""
        if banner:
            self.readonly_banner_label.setText(banner)
            self.readonly_banner_label.show()
        else:
            self.readonly_banner_label.clear()
            self.readonly_banner_label.hide()
        self._refresh_view_count()
        self._apply_decision_controls_enabled()
        self.prepare_dataset_button.setEnabled(bool(state.prepare_enabled))
        self.prepare_dataset_button.setToolTip(
            "" if state.prepare_enabled else state.prepare_tooltip
        )

    def set_decision_controls_enabled(self, enabled: bool) -> None:
        self._decision_controls_enabled = bool(enabled)
        self._apply_decision_controls_enabled()

    @staticmethod
    def _busy_reject_tooltip() -> str:
        return (
            "Une opération est en cours : attendez sa fin avant de modifier les statuts."
        )

    def _reject_controls_tooltip(self) -> str:
        if self._session.report is None:
            return "Aucune analyse disponible : lancez d'abord une analyse."
        if self._is_workflow_read_only():
            return lock_reason_tooltip(self._workflow_lock_reason)
        if (
            self._is_preparation_running()
            or self._worker_active
            or not self._decision_controls_enabled
        ):
            return self._busy_reject_tooltip()
        return ""

    def _sync_reject_tooltips(self) -> None:
        """Explique chaque bouton de rejet désactivé (zéro clic muet)."""
        total = self.model.rowCount()
        report_present = self._session.report is not None
        common_reason = self._reject_controls_tooltip()
        self.reject_all_button.setToolTip(
            "" if self.reject_all_button.isEnabled() else common_reason
        )
        self.clear_rejections_button.setToolTip(
            "" if self.clear_rejections_button.isEnabled() else common_reason
        )
        if self.reject_filtered_button.isEnabled():
            self.reject_filtered_button.setToolTip("")
            return
        duplicate_view = self._duplicate_view_active()
        lock_reason = self._effective_lock_reason(duplicate_view)
        if total == 0 and not report_present:
            tooltip = ""
        elif lock_reason == LOCK_REASON_DUPLICATES and duplicate_view:
            tooltip = (
                "Vue des originaux de doublons résolus : le rejet en lot y est "
                "désactivé. Rejetez un original individuellement ou via un "
                "autre filtre."
            )
        elif lock_reason is not None:
            tooltip = lock_reason_tooltip(lock_reason)
        elif (
            self._is_preparation_running()
            or self._worker_active
            or not self._decision_controls_enabled
        ):
            tooltip = self._busy_reject_tooltip()
        elif total == 0 or not report_present:
            tooltip = "" if total == 0 else common_reason
        elif self.proxy.rowCount() == 0:
            tooltip = (
                "Aucune photographie dans la vue filtrée : modifiez les filtres pour "
                "pouvoir rejeter en lot."
            )
        else:
            tooltip = common_reason
        self.reject_filtered_button.setToolTip(tooltip)

    def _apply_decision_controls_enabled(self) -> None:
        has_report = self._session.report is not None
        base_enabled = (
            self._decision_controls_enabled
            and not self._is_workflow_read_only()
            and not self._worker_active
        )
        self.reject_all_button.setEnabled(base_enabled and has_report)
        self.clear_rejections_button.setEnabled(base_enabled and has_report)
        duplicate_view = self._duplicate_view_active()
        lock_reason = self._effective_lock_reason(duplicate_view)
        self.reject_filtered_button.setEnabled(
            base_enabled
            and has_report
            and not self._is_preparation_running()
            and self.proxy.rowCount() > 0
            and lock_reason is None
        )
        self._sync_reject_tooltips()

    def refresh_status_counts(self) -> None:
        """Compteurs unifiés : kept + to_review = « Conservées »."""
        store = self._session.store
        if store is None:
            return
        counts = store.counts()
        conserved = counts.get("kept", 0) + counts.get("to_review", 0)
        rejected = counts.get("rejected", 0)
        unusable = counts.get("unusable", 0)
        total = conserved + rejected + unusable
        duplicate_count = sum(
            1 for path in self._session.duplicates.rejected
            if store.status_of(path) == PhotoStatus.REJECTED
        )
        rejected_text = f"Rejetées : {rejected}"
        if duplicate_count:
            rejected_text += f" (dont doublons : {duplicate_count})"
        rejected_color = "#ef4444" if rejected > 0 else "#6b7280"
        html_text = (
            f"Conservées : {conserved} — "
            f"<span style='color:{rejected_color}; font-weight:bold;'>"
            f"{rejected_text}</span> — "
            f"Non exploitables : {unusable} — Total : {total}"
        )
        self.status_summary_changed.emit(html_text)

    def reset_duplicate_filters(self) -> None:
        with self._selection_guard():
            self.proxy.set_hidden_paths(())
            self.proxy.set_lock_reason(self._workflow_lock_reason)
        self._sync_selection_to_views()

    def reset(self) -> None:
        """Réinitialise toutes les vues et masque le panneau."""
        self._shared_selection = []
        self._selection_anchor = None
        self._profile_groups = {}
        self._workflow_lock_reason = None
        self._worker_active = False
        self.readonly_banner_label.clear()
        self.readonly_banner_label.hide()
        with self._selection_guard():
            self.model.clear()
            self.timeline.clear_selection()
            self.gps_map.clear()
        self.gallery.set_path_overrides({})
        self.table.set_path_overrides({})
        self._clear_group_filter()
        self.filter_bar.reset_filters()
        self.filter_bar.search.clear()
        self.profile_view.clear()
        self._last_detail_path = None
        self.detail_scroll.verticalScrollBar().setValue(0)
        self.detail_label.setText(EMPTY_MESSAGE)
        self.reset_duplicate_filters()
        self.hide()

    # ------------------------------------------------------- vues & filtres
    def _set_active_view(self, target_widget: QWidget, active_button: QPushButton) -> None:
        self.view_stack.setCurrentWidget(target_widget)
        for button in (
            self.table_view_button,
            self.gallery_view_button,
            self.timeline_view_button,
            self.gps_view_button,
            self.profile_view_button,
        ):
            button.setChecked(button is active_button)
        if not self._sync_detail_for_active_view():
            self._update_detail()

    def _show_table_view(self) -> None:
        self._set_active_view(self.table, self.table_view_button)

    def _show_gallery_view(self) -> None:
        self._set_active_view(self.gallery, self.gallery_view_button)

    def _show_timeline_view(self) -> None:
        self._set_active_view(self.timeline, self.timeline_view_button)

    def _show_gps_view(self) -> None:
        self._set_active_view(self.gps_map, self.gps_view_button)

    def _show_profile_view(self) -> None:
        self._set_active_view(self.profile_view, self.profile_view_button)

    def _show_photo_in_table(self, relative_path: str) -> None:
        """Bascule vers le tableau et sélectionne la photographie demandée."""
        if not relative_path:
            return
        row = self.model.row_of(relative_path)
        if row is None:
            return
        proxy_index = self.proxy.mapFromSource(self.model.row_index(row))
        if not proxy_index.isValid():
            return
        self._show_table_view()
        self._select_paths_in_views([relative_path])
        self.table.scrollTo(proxy_index, QAbstractItemView.PositionAtCenter)
        self.table.setFocus()

    def _show_photo_in_gallery(self, relative_path: str) -> None:
        """Bascule vers la galerie et sélectionne la photographie demandée."""
        if not relative_path:
            return
        row = self.model.row_of(relative_path)
        if row is None:
            return
        proxy_index = self.proxy.mapFromSource(self.model.row_index(row))
        if not proxy_index.isValid():
            return
        self._show_gallery_view()
        self._select_paths_in_views([relative_path])
        self.gallery.scrollTo(proxy_index, QAbstractItemView.PositionAtCenter)
        self.gallery.setFocus()

    def _show_photo_in_timeline(self, relative_path: str) -> None:
        """Bascule vers la frise et sélectionne la photographie demandée."""
        if not relative_path:
            return
        if not self.timeline.select_path(relative_path):
            return
        self._show_timeline_view()

    def _show_photo_in_gps_map(self, relative_path: str) -> None:
        """Bascule vers la carte GPS et centre sur la photographie demandée."""
        if not relative_path:
            return
        if not self.gps_map.select_path(relative_path):
            return
        self._show_gps_view()

    def _apply_group_filter(self, kind: str, key: object, label: str) -> None:
        """Filtre le proxy sur ce groupe et bascule vers la vue tableau."""
        self._set_proxy_filter("group_filter", (kind, key))
        self.group_chip.setText(f"{KIND_FILTER_LABELS.get(kind, kind)} : {label}  \u2715")
        self.group_chip.show()
        self._show_table_view()

    def apply_global_group_filter(
        self, kind: str, key: object, label: str
    ) -> None:
        """Applique un filtre de groupe issu du tableau de bord global.

        Redemander le format actif le retire ; sinon un format filtre la vue courante
        (Profil passe au tableau). Tout autre groupe affiche le tableau.
        """
        if kind != "format":
            self._apply_group_filter(kind, key, label)
            return
        if self.proxy.group_filter == (kind, key):
            self._clear_group_filter()
            return
        self._set_proxy_filter("group_filter", (kind, key))
        self.group_chip.setText(f"Format : {label}  \u2715")
        self.group_chip.show()
        if self.view_stack.currentWidget() is self.profile_view:
            self._show_table_view()

    def _clear_group_filter(self) -> None:
        self._set_proxy_filter("group_filter", None)
        self.group_chip.hide()

    @contextmanager
    def _selection_guard(self):
        """Suspend la prise en compte des ``selectionChanged`` des vues."""
        previous = self._selection_change_suspended
        self._selection_change_suspended = True
        try:
            yield
        finally:
            self._selection_change_suspended = previous

    def _set_proxy_filter(self, name: str, value: object) -> None:
        """Modifie un filtre sans perdre la sélection partagée, puis resynchronise."""
        with self._selection_guard():
            self.proxy.set_filter(name, value)
        self._sync_selection_to_views()

    def _normalize_selection_paths(self, paths: Sequence[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for path in paths or ():
            if not isinstance(path, str) or not path or path in seen:
                continue
            if self.model.row_of(path) is None:
                continue
            seen.add(path)
            normalized.append(path)
        return normalized

    def _apply_table_gallery_selection(
        self, paths: Sequence[str], *, skip: QWidget | None = None
    ) -> None:
        indexes = []
        for path in paths:
            row = self.model.row_of(path)
            if row is None:
                continue
            proxy_index = self.proxy.mapFromSource(self.model.row_index(row))
            if proxy_index.isValid():
                indexes.append(proxy_index)
        for view in (self.table, self.gallery):
            if view is skip:
                continue
            selection = view.selectionModel()
            if selection is None:
                continue
            selection.blockSignals(True)
            selection.clearSelection()
            for proxy_index in indexes:
                flags = QItemSelectionModel.Select
                if view is self.table:
                    flags |= QItemSelectionModel.Rows
                selection.select(proxy_index, flags)
            if indexes:
                selection.setCurrentIndex(indexes[0], QItemSelectionModel.NoUpdate)
            selection.blockSignals(False)

    def _sync_selection_to_views(self, *, source: QWidget | None = None) -> None:
        """Applique la sélection partagée aux 4 vues sans réémettre de signaux.

        ``source`` est la vue à l'origine du changement (``None`` pour une
        synchronisation programmatique) : elle n'est pas resélectionnée afin de
        préserver son index courant, ancre de la sélection clavier native
        (Shift+flèches) dans le tableau et la galerie.
        """
        if self._syncing_selection:
            return
        self._syncing_selection = True
        try:
            with self._selection_guard():
                paths = tuple(self._shared_selection)
                self._apply_table_gallery_selection(paths, skip=source)
                self.timeline.set_selected_paths(paths)
                self.gps_map.set_selected_paths(paths)
        finally:
            self._syncing_selection = False

    def _apply_shared_selection(
        self, paths: Sequence[str], *, anchor: str | None = None
    ) -> None:
        normalized = self._normalize_selection_paths(paths)
        selected = set(normalized)
        if not normalized:
            chosen_anchor = None
        elif anchor and anchor in selected:
            chosen_anchor = anchor
        elif self._selection_anchor in selected:
            chosen_anchor = self._selection_anchor
        else:
            chosen_anchor = normalized[0]
        self._shared_selection = normalized
        self._selection_anchor = chosen_anchor
        self._sync_selection_to_views()
        self._update_detail()

    def _on_view_selection_changed(
        self, paths: list[str], *, source: QWidget | None = None
    ) -> None:
        """Met à jour la sélection partagée depuis une interaction dans une vue."""
        if self._selection_change_suspended or self._syncing_selection:
            return
        normalized = self._normalize_selection_paths(paths)
        old_set = set(self._shared_selection)
        selected = set(normalized)
        added = [path for path in normalized if path not in old_set]
        if not normalized:
            anchor = None
        elif len(added) == 1:
            anchor = added[0]
        elif added:
            anchor = added[-1]
        elif self._selection_anchor in selected:
            anchor = self._selection_anchor
        else:
            anchor = normalized[0]
        self._shared_selection = normalized
        self._selection_anchor = anchor
        self._sync_selection_to_views(source=source)
        self._update_detail()

    def _select_paths_in_views(self, paths: list[str]) -> None:
        """Sélection programmatique partagée (navigation, tests historiques)."""
        self._apply_shared_selection(
            paths, anchor=paths[0] if paths else None
        )

    def _selected_paths(self) -> list[str]:
        return list(self._shared_selection)

    def _selected_summary(self) -> tuple[str | None, int]:
        """Retourne ``(photo principale, nombre_total)`` depuis l'état partagé."""
        if not self._shared_selection:
            return None, 0
        anchor = self._selection_anchor
        if anchor not in self._shared_selection:
            anchor = self._shared_selection[0]
        return anchor, len(self._shared_selection)

    def _filtered_paths(self) -> list[str]:
        paths = []
        for row in range(self.proxy.rowCount()):
            source_index = self.proxy.mapToSource(self.proxy.row_index(row))
            path = self.model.relative_path(source_index.row())
            if path:
                paths.append(path)
        return paths

    # ------------------------------------------------------- rejets & détail
    def _is_preparation_running(self) -> bool:
        return self._coordinator.active_task is WorkerTask.PREPARATION

    def _on_model_rejection_toggled(self, relative_path: str, rejected: bool) -> None:
        store = self._session.store
        if store is None:
            return
        if self._rejections_blocked():
            actual = store.status_of(relative_path)
            with self._selection_guard():
                self.model.set_status_codes({relative_path: actual.value})
            return
        target = PhotoStatus.REJECTED if rejected else PhotoStatus.TO_REVIEW
        with self._selection_guard():
            store.set_status([relative_path], target)
            actual = store.status_of(relative_path)
            if actual != target:
                self.model.set_status_codes({relative_path: actual.value})
        self.refresh_status_counts()
        self._sync_selection_to_views()

    def _set_rejection(self, paths: list[str], rejected: bool) -> None:
        store = self._session.store
        if store is None or not paths or self._rejections_blocked():
            return
        target = PhotoStatus.REJECTED if rejected else PhotoStatus.TO_REVIEW
        with self._selection_guard():
            store.set_status(paths, target)
            applied = {path: store.status_of(path).value for path in paths}
            self.model.set_status_codes(applied)
        self.refresh_status_counts()
        self._sync_selection_to_views()

    def _reject_all(self) -> None:
        if not self._session.store or self._rejections_blocked():
            return
        paths = self.model.paths()
        if not paths:
            return
        text = (
            "Rejeter toutes les photographies (les fichiers « Non exploitable » "
            "restent verrouillés) ?"
        )
        keepers = self._session.duplicates.keepers
        if keepers:
            text += (
                f"\n\nCela inclut les {len(keepers)} original(s) "
                "des groupes de doublons."
            )
        answer = QMessageBox.question(self, "Rejeter toutes les photos", text)
        if answer == QMessageBox.Yes:
            self._set_rejection(paths, rejected=True)

    def _reject_filtered(self) -> None:
        if self._rejections_blocked():
            return
        if (
            self._session.duplicates.resolved
            and self.filter_bar.rule.currentData() == "duplicate_exact"
        ):
            # Cette vue sert uniquement à inspecter les originaux : un rejet
            # en lot serait une erreur de manipulation (rejet toujours possible
            # individuellement ou via un autre filtre).
            return
        self._set_rejection(self._filtered_paths(), rejected=True)

    def _clear_rejections(self) -> None:
        if self._session.store and not self._rejections_blocked():
            duplicate_rejected = self._session.duplicates.rejected
            rejected = [
                path for path in self.model.paths()
                if path not in duplicate_rejected
                and self.model.status_code(path) == PhotoStatus.REJECTED.value
            ]
            self._set_rejection(rejected, rejected=False)

    def _refresh_view_count(self) -> None:
        """Met à jour le compteur de la vue filtrée et la portée du rejet en lot.

        Dénominateur = photos du rapport (pas total_files_detected, qui inclut les
        non-images) ; numérateur = lignes visibles, non exploitables incluses.
        """
        total = self.model.rowCount()
        visible = self.proxy.rowCount()
        duplicate_view = self._duplicate_view_active()
        lock_reason = self._effective_lock_reason(duplicate_view)
        self.proxy.set_lock_reason(lock_reason)
        # Le Profil décrit le dataset entier, pas la vue filtrée : deux nombres
        # contradictoires à l'écran seraient pires que pas de nombre.
        self.view_count_label.setVisible(
            self.view_stack.currentWidget() is not self.profile_view
        )
        if total == 0:
            self.view_count_label.setText("")
            self.reject_filtered_button.setText("Rejeter la vue filtrée")
            self.reject_filtered_button.setEnabled(False)
            self.reject_filtered_button.setToolTip("")
            common_reason = self._reject_controls_tooltip()
            self.reject_all_button.setToolTip(
                "" if self.reject_all_button.isEnabled() else common_reason
            )
            self.clear_rejections_button.setToolTip(
                "" if self.clear_rejections_button.isEnabled() else common_reason
            )
            return
        word = "photographie" if total == 1 else "photographies"
        if visible == total:
            self.view_count_label.setText(f"{total} {word}")
        else:
            self.view_count_label.setText(f"{visible} sur {total} {word}")
        rejectable = 0 if lock_reason is not None else visible
        self.reject_filtered_button.setText(
            f"Rejeter la vue filtrée ({rejectable})"
        )
        self._apply_decision_controls_enabled()

    def _on_model_data_changed(self, top_left, bottom_right, *_args) -> None:
        self.refresh_status_counts()
        if not self._last_detail_path or self._detail_forced_collapsed:
            return
        row = self.model.row_of(self._last_detail_path)
        if (
            row is not None
            and top_left.isValid()
            and bottom_right.isValid()
            and top_left.row() <= row <= bottom_right.row()
        ):
            self._update_detail()

    def _update_detail(self) -> None:
        if self._detail_forced_collapsed:
            return
        if type(self)._selected_paths is not ResultsPanel._selected_paths:
            paths = self._selected_paths()
            path = paths[0] if paths else None
            selected_count = len(paths)
        elif (
            self._selected_paths_override is not None
            and (override_paths := self._selected_paths_override()) is not None
        ):
            path = override_paths[0] if override_paths else None
            selected_count = len(override_paths)
        else:
            path, selected_count = self._selected_summary()
        report = self._session.report
        if not path or report is None:
            if self._last_detail_path is not None:
                self._last_detail_path = None
                self.detail_scroll.verticalScrollBar().setValue(0)
            self.detail_label.setText(EMPTY_MESSAGE)
            return
        if path != self._last_detail_path:
            self._last_detail_path = path
            self.detail_scroll.verticalScrollBar().setValue(0)
        photo = self._session.photos_by_path.get(path)
        status_code = (
            self.model.status_code(path)
            if self.model.row_of(path) is not None
            else None
        )
        self.detail_label.setText(
            build_detail_html(
                path,
                photo,
                report.findings_for(path),
                self._profile_groups,
                focal_rounding_mm=self._focal_rounding,
                selected_count=selected_count,
                status_code=status_code,
            )
        )