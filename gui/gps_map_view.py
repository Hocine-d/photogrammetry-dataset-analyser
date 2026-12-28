"""Vue « Carte GPS » de l'espace « Explorer et trier » : positions métriques relatives des photographies.

Affiche les photographies géolocalisées en projection locale (Est / Nord en
mètres) avec un rapport d'aspect 1:1, trajectoire chronologique optionnelle,
modes de coloration, sélection multiple, menu contextuel et export PNG 2× DPR.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from html import escape as html_escape
from pathlib import Path

from PySide6.QtCore import QAbstractProxyModel, QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QResizeEvent,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from core.models import (
    PHOTO_STATUS_LABELS,
    SEVERITY_LABELS,
    SEVERITY_ORDER,
    DatasetReport,
    PhotoRecord,
    PhotoStatus,
    Severity,
)
from gui import CONTEXT_MENU_QSS
from gui.gps_projection import (
    GpsProjectionResult,
    ProjectedPoint,
    filter_projection,
    format_distance_fr,
    nice_metric_step,
    project_photos,
)
from gui.workflow_state import (
    LOCK_REASON_DUPLICATES,
    lock_reason_menu_label,
    lock_reason_tooltip,
    model_lock_reason,
)
from rules.catalog import RuleCategory, rule_category

_STATUS_COLORS: dict[PhotoStatus, QColor] = {
    PhotoStatus.TO_REVIEW: QColor("#22c55e"),
    PhotoStatus.KEPT: QColor("#22c55e"),
    PhotoStatus.REJECTED: QColor("#ef4444"),
    PhotoStatus.UNUSABLE: QColor("#6b7280"),
}

_SEVERITY_COLORS: dict[Severity, QColor] = {
    Severity.PROBLEMATIQUE: QColor("#ef4444"),
    Severity.AVERTISSEMENT: QColor("#f59e0b"),
    Severity.ATTENTION: QColor("#e6ea08"),
    Severity.INFORMATION: QColor("#38bdf8"),
}

_PALETTES: dict[str, tuple[tuple[int, int, int], ...]] = {
    "Spectral": (
        (59, 130, 246),
        (6, 182, 212),
        (34, 197, 94),
        (234, 179, 8),
        (239, 68, 68),
    ),
    "Océan": (
        (30, 58, 138),
        (14, 116, 144),
        (20, 184, 166),
        (103, 232, 249),
    ),
    "Braise": (
        (153, 27, 27),
        (220, 38, 38),
        (249, 115, 22),
        (250, 204, 21),
    ),
}

_COLOR_MODES: tuple[str, ...] = (
    "Statut",
    "Altitude",
    "Chronologie",
    "Appareil",
    "Focale",
    "Niveau",
)

_MUTED_HEX = "#6b7280"
_BG_COLOR = QColor("#11161d")
_GRID_COLOR = QColor("#1f2937")
_AXIS_COLOR = QColor("#334155")
_TRACK_COLOR = QColor(148, 163, 184, 115)


def _interpolate_palette(palette_name: str, t: float) -> QColor:
    stops = _PALETTES.get(palette_name, _PALETTES["Spectral"])
    clamped = max(0.0, min(1.0, t))
    if len(stops) == 1:
        r, g, b = stops[0]
        return QColor(r, g, b)
    scaled = clamped * (len(stops) - 1)
    idx = min(int(scaled), len(stops) - 2)
    frac = scaled - idx
    r0, g0, b0 = stops[idx]
    r1, g1, b1 = stops[idx + 1]
    return QColor(
        round(r0 + (r1 - r0) * frac),
        round(g0 + (g1 - g0) * frac),
        round(b0 + (b1 - b0) * frac),
    )


def _status_display_label(status: PhotoStatus) -> str:
    if status in (PhotoStatus.TO_REVIEW, PhotoStatus.KEPT):
        return "Conservée"
    return PHOTO_STATUS_LABELS[status.value]


@dataclass(frozen=True, slots=True)
class _RenderedNode:
    point: ProjectedPoint
    photo: PhotoRecord
    status: PhotoStatus
    severity: Severity | None
    color: QColor


class _GpsMapCanvas(QWidget):
    """Zone de tracé interactive 1:1 des positions GPS relatives."""

    selectionChanged = Signal(list)
    rejectionRequested = Signal(list, bool)
    showInTableRequested = Signal(str)
    showInGalleryRequested = Signal(str)
    showInTimelineRequested = Signal(str)

    def __init__(
        self,
        is_rejections_locked: Callable[[], bool],
        parent: QWidget | None = None,
        *,
        lock_reason_getter: Callable[[], str | None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setMinimumHeight(320)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMouseTracking(True)

        self._is_rejections_locked = is_rejections_locked
        self._lock_reason_getter = lock_reason_getter
        self._projection: GpsProjectionResult = project_photos(())
        self._nodes: tuple[_RenderedNode, ...] = ()
        self._nodes_by_path: dict[str, _RenderedNode] = {}
        self._visible_nodes: list[_RenderedNode] = []

        self._hide_rejected = False
        self._show_track = True
        self._show_grid = True
        self._include_outliers = False

        self._selected_paths: set[str] = set()
        self._hovered_path: str | None = None

        self._center_east_m = 0.0
        self._center_north_m = 0.0
        self._px_per_m = 1.0
        self._needs_fit = True
        self._pending_center_path: str | None = None

        self._drag_mode: str | None = None  # "pan" | "box"
        self._drag_origin = QPointF()
        self._drag_current = QPointF()
        self._pan_start_east = 0.0
        self._pan_start_north = 0.0

    # ------------------------------------------------------------------ État
    def set_scene(
        self,
        projection: GpsProjectionResult,
        nodes: tuple[_RenderedNode, ...],
        *,
        preserve_view: bool = False,
    ) -> None:
        self._projection = projection
        self._nodes = nodes
        self._nodes_by_path = {n.point.relative_path: n for n in nodes}
        valid_paths = set(self._nodes_by_path.keys())
        self._selected_paths &= valid_paths
        if self._hovered_path not in valid_paths:
            self._hovered_path = None
        self._rebuild_visible_nodes()
        if not preserve_view:
            self._needs_fit = True
            self._pending_center_path = None
        if self._needs_fit:
            self.fit_view()
        elif self._pending_center_path is not None:
            self._apply_pending_center()
        else:
            self.update()

    def set_hide_rejected(self, enabled: bool) -> None:
        self._hide_rejected = enabled
        self._rebuild_visible_nodes()
        self.update()

    def set_show_track(self, enabled: bool) -> None:
        self._show_track = enabled
        self.update()

    def set_show_grid(self, enabled: bool) -> None:
        self._show_grid = enabled
        self.update()

    def set_include_outliers(self, enabled: bool) -> None:
        self._include_outliers = enabled
        self._rebuild_visible_nodes()
        self.fit_view()

    def select_paths(self, paths: Sequence[str], *, center: bool = False) -> None:
        available = [p for p in paths if p in self._nodes_by_path]
        self._selected_paths = set(available)
        self._rebuild_visible_nodes()
        if center and available:
            node = self._nodes_by_path[available[0]]
            # Si la carte n'a jamais été cadrée (ex. jamais affichée), différer
            # le calcul d'échelle au premier affichage tout en gardant la cible centrée.
            self._pending_center_path = available[0] if self._needs_fit else None
            self._center_east_m = node.point.east_m
            self._center_north_m = node.point.north_m
            self._needs_fit = False
        self.update()

    def selected_paths(self) -> list[str]:
        return [
            n.point.relative_path
            for n in self._nodes
            if n.point.relative_path in self._selected_paths
        ]

    def _rebuild_visible_nodes(self) -> None:
        nodes: list[_RenderedNode] = []
        for node in self._nodes:
            if self._hide_rejected and node.status == PhotoStatus.REJECTED:
                continue
            nodes.append(node)
        nodes.sort(
            key=lambda n: (
                1 if n.point.relative_path in self._selected_paths else 0,
                0 if n.status == PhotoStatus.REJECTED else 1,
                n.point.relative_path,
            )
        )
        self._visible_nodes = nodes

    # ------------------------------------------------------------ Géométrie 1:1
    def fit_view(self) -> None:
        self._pending_center_path = None
        if not self._projection.has_points:
            self._center_east_m = 0.0
            self._center_north_m = 0.0
            self._px_per_m = 1.0
            self._needs_fit = not self.isVisible()
            self.update()
            return

        if not self.isVisible() or self.width() <= 24 or self.height() <= 24:
            self._needs_fit = True
            return

        if self._include_outliers or self._projection.outlier_count == 0:
            min_e, max_e = self._projection.min_east_m, self._projection.max_east_m
            min_n, max_n = self._projection.min_north_m, self._projection.max_north_m
        else:
            min_e = self._projection.cluster_min_east_m
            max_e = self._projection.cluster_max_east_m
            min_n = self._projection.cluster_min_north_m
            max_n = self._projection.cluster_max_north_m

        span_e = max(max_e - min_e, 2.0)
        span_n = max(max_n - min_n, 2.0)
        px_per_m = min(
            (self.width() * 0.80) / span_e,
            (self.height() * 0.80) / span_n,
        )
        self._px_per_m = max(1e-5, min(2000.0, px_per_m))
        self._center_east_m = 0.5 * (min_e + max_e)
        self._center_north_m = 0.5 * (min_n + max_n)
        self._needs_fit = False
        self.update()

    def _world_to_screen(self, east_m: float, north_m: float) -> QPointF:
        sx = self.width() * 0.5 + (east_m - self._center_east_m) * self._px_per_m
        sy = self.height() * 0.5 - (north_m - self._center_north_m) * self._px_per_m
        return QPointF(sx, sy)

    def _screen_to_world(self, sx: float, sy: float) -> tuple[float, float]:
        east_m = self._center_east_m + (sx - self.width() * 0.5) / self._px_per_m
        north_m = self._center_north_m - (sy - self.height() * 0.5) / self._px_per_m
        return east_m, north_m

    def _nodes_near(self, pos: QPointF, radius_px: float = 9.0) -> list[_RenderedNode]:
        hits: list[tuple[float, _RenderedNode]] = []
        r2 = radius_px * radius_px
        for node in reversed(self._visible_nodes):
            sp = self._world_to_screen(node.point.east_m, node.point.north_m)
            dx = sp.x() - pos.x()
            dy = sp.y() - pos.y()
            d2 = dx * dx + dy * dy
            if d2 <= r2:
                hits.append((d2, node))
        hits.sort(key=lambda item: item[0])
        return [item[1] for item in hits]

    def _apply_pending_center(self) -> None:
        target = self._pending_center_path
        if (
            target is None
            or not self.isVisible()
            or self.width() <= 24
            or self.height() <= 24
        ):
            return
        self._pending_center_path = None
        node = self._nodes_by_path.get(target)
        self.fit_view()
        if node is not None:
            self._center_east_m = node.point.east_m
            self._center_north_m = node.point.north_m
            self._needs_fit = False

    # ------------------------------------------------------------ Événements Qt
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if self._needs_fit:
            self.fit_view()
        elif self._pending_center_path is not None:
            self._apply_pending_center()

    def wheelEvent(self, event: QWheelEvent) -> None:
        if not self._projection.has_points:
            return
        delta = event.angleDelta().y()
        if delta == 0:
            return
        pos = event.position()
        east_at_cursor, north_at_cursor = self._screen_to_world(pos.x(), pos.y())
        factor = 1.2 if delta > 0 else (1.0 / 1.2)
        new_px_per_m = max(1e-5, min(5000.0, self._px_per_m * factor))
        self._px_per_m = new_px_per_m
        self._center_east_m = (
            east_at_cursor - (pos.x() - self.width() * 0.5) / new_px_per_m
        )
        self._center_north_m = (
            north_at_cursor + (pos.y() - self.height() * 0.5) / new_px_per_m
        )
        self._needs_fit = False
        self._pending_center_path = None
        self.update()
        event.accept()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        if event.button() == Qt.MiddleButton or (
            event.button() == Qt.LeftButton and (event.modifiers() & Qt.ShiftModifier)
        ):
            self._drag_mode = "pan"
            self._drag_origin = pos
            self._pan_start_east = self._center_east_m
            self._pan_start_north = self._center_north_m
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return

        if event.button() == Qt.LeftButton:
            self._drag_mode = "box"
            self._drag_origin = pos
            self._drag_current = pos
            event.accept()
            return

        if event.button() == Qt.RightButton:
            hits = self._nodes_near(pos)
            if hits and hits[0].point.relative_path not in self._selected_paths:
                self._selected_paths = {hits[0].point.relative_path}
                self._rebuild_visible_nodes()
                self.update()
                self.selectionChanged.emit(self.selected_paths())
            self.show_context_menu(event.globalPosition().toPoint(), pos)
            event.accept()
            return

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        if self._drag_mode == "pan":
            dx = pos.x() - self._drag_origin.x()
            dy = pos.y() - self._drag_origin.y()
            self._center_east_m = self._pan_start_east - dx / self._px_per_m
            self._center_north_m = self._pan_start_north + dy / self._px_per_m
            self._needs_fit = False
            self._pending_center_path = None
            self.update()
            event.accept()
            return

        if self._drag_mode == "box":
            self._drag_current = pos
            self.update()
            event.accept()
            return

        hits = self._nodes_near(pos)
        new_hover = hits[0].point.relative_path if hits else None
        if new_hover != self._hovered_path:
            self._hovered_path = new_hover
            self.setCursor(Qt.PointingHandCursor if new_hover else Qt.ArrowCursor)
            self.update()

        if hits:
            QToolTip.showText(
                event.globalPosition().toPoint(),
                self._format_tooltip(hits),
                self,
            )
        else:
            QToolTip.hideText()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._drag_mode == "pan":
            self._drag_mode = None
            self.setCursor(Qt.ArrowCursor)
            event.accept()
            return

        if self._drag_mode == "box" and event.button() == Qt.LeftButton:
            pos = event.position()
            self._drag_mode = None
            ctrl = bool(event.modifiers() & Qt.ControlModifier)
            dist = math.hypot(
                pos.x() - self._drag_origin.x(),
                pos.y() - self._drag_origin.y(),
            )
            if dist < 4.0:
                hits = self._nodes_near(pos)
                if hits:
                    clicked_path = hits[0].point.relative_path
                    if ctrl:
                        if clicked_path in self._selected_paths:
                            self._selected_paths.remove(clicked_path)
                        else:
                            self._selected_paths.add(clicked_path)
                    else:
                        self._selected_paths = {clicked_path}
                elif not ctrl:
                    self._selected_paths.clear()
            else:
                rect = QRectF(self._drag_origin, pos).normalized()
                in_box = {
                    n.point.relative_path
                    for n in self._visible_nodes
                    if rect.contains(
                        self._world_to_screen(n.point.east_m, n.point.north_m)
                    )
                }
                if ctrl:
                    self._selected_paths |= in_box
                else:
                    self._selected_paths = in_box

            self._rebuild_visible_nodes()
            self.update()
            self.selectionChanged.emit(self.selected_paths())
            event.accept()
            return

        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            self.fit_view()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def _current_lock_reason(self) -> str | None:
        if self._lock_reason_getter is not None:
            reason = self._lock_reason_getter()
            if reason:
                return reason
        if self._is_rejections_locked():
            return LOCK_REASON_DUPLICATES
        return None

    def show_context_menu(self, global_pos: QPoint, _local_pos: QPointF) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(CONTEXT_MENU_QSS)
        sel = self.selected_paths()
        mutable = [
            p
            for p in sel
            if self._nodes_by_path[p].status != PhotoStatus.UNUSABLE
        ]
        lock_reason = self._current_lock_reason()

        if sel and not mutable:
            locked_act = menu.addAction("Non exploitable — état verrouillé")
            locked_act.setEnabled(False)
        elif sel:
            has_rejected = any(
                self._nodes_by_path[p].status == PhotoStatus.REJECTED
                for p in mutable
            )
            has_not_rejected = any(
                self._nodes_by_path[p].status != PhotoStatus.REJECTED
                for p in mutable
            )
            if has_not_rejected:
                if lock_reason is not None:
                    rej_act = menu.addAction(lock_reason_menu_label(lock_reason))
                    rej_act.setEnabled(False)
                    rej_act.setToolTip(lock_reason_tooltip(lock_reason))
                else:
                    rej_act = menu.addAction(f"Rejeter la sélection ({len(mutable)})")
                    rej_act.triggered.connect(
                        lambda: self.rejectionRequested.emit(mutable, True)
                    )
            if has_rejected:
                keep_act = menu.addAction(f"Conserver la sélection ({len(mutable)})")
                if lock_reason not in (None, LOCK_REASON_DUPLICATES):
                    keep_act.setEnabled(False)
                    keep_act.setToolTip(lock_reason_tooltip(lock_reason))
                else:
                    keep_act.triggered.connect(
                        lambda: self.rejectionRequested.emit(mutable, False)
                    )
            menu.addSeparator()

        if len(sel) == 1:
            target = sel[0]
            node = self._nodes_by_path[target]
            table_act = menu.addAction("Afficher dans le tableau")
            table_act.triggered.connect(
                lambda: self.showInTableRequested.emit(target)
            )
            gallery_act = menu.addAction("Afficher dans la galerie")
            gallery_act.triggered.connect(
                lambda: self.showInGalleryRequested.emit(target)
            )
            timeline_act = menu.addAction("Localiser dans la frise temporelle")
            timeline_act.setEnabled(node.photo.datetime_original is not None)
            timeline_act.triggered.connect(
                lambda: self.showInTimelineRequested.emit(target)
            )
            menu.addSeparator()

        fit_act = menu.addAction("Recentrer la carte")
        fit_act.triggered.connect(self.fit_view)
        menu.exec(global_pos)

    @staticmethod
    def _format_tooltip(hits: Sequence[_RenderedNode]) -> str:
        primary = hits[0]
        pt = primary.point
        photo = primary.photo
        lines = [
            f"<b>{html_escape(pt.relative_path)}</b>",
            f"Position relative : Est {pt.east_m:+.1f} m · Nord {pt.north_m:+.1f} m",
            f"WGS84 : {pt.latitude:.6f}°, {pt.longitude:.6f}°",
        ]
        if pt.altitude_m is not None:
            lines.append(f"Altitude : {pt.altitude_m:.1f} m")
        lines.append(f"Statut : {_status_display_label(primary.status)}")
        if primary.severity is not None:
            lines.append(f"Niveau : {SEVERITY_LABELS[primary.severity.value]}")
        if photo.camera_label:
            lines.append(f"Appareil : {html_escape(photo.camera_label)}")
        if photo.focal_length_mm is not None:
            lines.append(f"Focale : {photo.focal_length_mm:.1f} mm")
        if pt.is_outlier:
            lines.append("<i>Point éloigné du groupe principal</i>")
        if len(hits) > 1:
            extra = len(hits) - 1
            preview = ", ".join(html_escape(n.point.filename) for n in hits[1:4])
            suffix = "…" if extra > 3 else ""
            lines.append(
                f"<i>+{extra} autre(s) photographie(s) proche(s) : {preview}{suffix}</i>"
            )
        return "<br>".join(lines)

    # ------------------------------------------------------------------ Rendu
    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.fillRect(self.rect(), _BG_COLOR)

        if not self._projection.has_points:
            self._paint_empty_state(painter)
            return

        if self._needs_fit:
            self.fit_view()
        elif self._pending_center_path is not None:
            self._apply_pending_center()

        if self._show_grid:
            self._paint_grid(painter)
        if self._show_track:
            self._paint_tracks(painter)
        self._paint_points(painter)
        self._paint_scale_bar(painter)
        self._paint_north_arrow(painter)
        if self._drag_mode == "box":
            self._paint_selection_box(painter)

    def _paint_empty_state(self, painter: QPainter) -> None:
        painter.setPen(QColor("#9aa3b2"))
        msg = "Aucune coordonnée GPS exploitable dans les photographies affichées."
        if self._projection.incomplete_gps_count > 0:
            msg += (
                f"\n({self._projection.incomplete_gps_count} photographie(s) "
                "avec données GPS incomplètes)"
            )
        painter.drawText(self.rect(), Qt.AlignCenter, msg)

    def _paint_grid(self, painter: QPainter) -> None:
        w = float(self.width())
        h = float(self.height())
        min_e, max_n = self._screen_to_world(0.0, 0.0)
        max_e, min_n = self._screen_to_world(w, h)
        visible_span = max(max_e - min_e, max_n - min_n)
        step = nice_metric_step(visible_span / 5.5)

        font = painter.font()
        font.setPointSize(8)
        painter.setFont(font)

        cur_e = math.floor(min_e / step) * step
        while cur_e <= max_e:
            sx = self._world_to_screen(cur_e, 0.0).x()
            is_origin = math.isclose(cur_e, 0.0, abs_tol=step * 1e-6)
            painter.setPen(
                QPen(_AXIS_COLOR if is_origin else _GRID_COLOR, 1.2 if is_origin else 1.0)
            )
            painter.drawLine(QPointF(sx, 0.0), QPointF(sx, h))
            painter.setPen(QColor("#64748b"))
            label = f"{cur_e:+.0f}\u00a0m" if step >= 1 else f"{cur_e:+.1f}\u00a0m"
            painter.drawText(QPointF(sx + 4.0, h - 8.0), label)
            cur_e += step

        cur_n = math.floor(min_n / step) * step
        while cur_n <= max_n:
            sy = self._world_to_screen(0.0, cur_n).y()
            is_origin = math.isclose(cur_n, 0.0, abs_tol=step * 1e-6)
            painter.setPen(
                QPen(_AXIS_COLOR if is_origin else _GRID_COLOR, 1.2 if is_origin else 1.0)
            )
            painter.drawLine(QPointF(0.0, sy), QPointF(w, sy))
            painter.setPen(QColor("#64748b"))
            label = f"{cur_n:+.0f}\u00a0m" if step >= 1 else f"{cur_n:+.1f}\u00a0m"
            painter.drawText(QPointF(8.0, sy - 4.0), label)
            cur_n += step

        origin_sp = self._world_to_screen(0.0, 0.0)
        if -20 <= origin_sp.x() <= w + 20 and -20 <= origin_sp.y() <= h + 20:
            painter.setPen(QPen(QColor("#94a3b8"), 1.2))
            painter.drawLine(
                QPointF(origin_sp.x() - 6.0, origin_sp.y()),
                QPointF(origin_sp.x() + 6.0, origin_sp.y()),
            )
            painter.drawLine(
                QPointF(origin_sp.x(), origin_sp.y() - 6.0),
                QPointF(origin_sp.x(), origin_sp.y() + 6.0),
            )

    def _paint_tracks(self, painter: QPainter) -> None:
        visible_paths = {n.point.relative_path for n in self._visible_nodes}
        painter.setPen(QPen(_TRACK_COLOR, 1.4))

        for segment in self._projection.track_segments:
            pts: list[QPointF] = []
            for rel_path in segment:
                if rel_path not in visible_paths:
                    if len(pts) >= 2:
                        self._draw_polyline_with_arrows(painter, pts)
                    pts = []
                    continue
                node = self._nodes_by_path[rel_path]
                pts.append(self._world_to_screen(node.point.east_m, node.point.north_m))
            if len(pts) >= 2:
                self._draw_polyline_with_arrows(painter, pts)

    @staticmethod
    def _draw_polyline_with_arrows(painter: QPainter, pts: Sequence[QPointF]) -> None:
        path = QPainterPath(pts[0])
        for p in pts[1:]:
            path.lineTo(p)
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(path)

        painter.setBrush(_TRACK_COLOR)
        for p0, p1 in zip(pts[:-1], pts[1:], strict=True):
            dx = p1.x() - p0.x()
            dy = p1.y() - p0.y()
            seg_len = math.hypot(dx, dy)
            if seg_len < 24.0:
                continue
            mid = QPointF((p0.x() + p1.x()) * 0.5, (p0.y() + p1.y()) * 0.5)
            ux, uy = dx / seg_len, dy / seg_len
            px, py = -uy, ux
            tip = QPointF(mid.x() + ux * 4.5, mid.y() + uy * 4.5)
            left = QPointF(mid.x() - ux * 3.5 + px * 3.0, mid.y() - uy * 3.5 + py * 3.0)
            right = QPointF(mid.x() - ux * 3.5 - px * 3.0, mid.y() - uy * 3.5 - py * 3.0)
            painter.drawPolygon(QPolygonF([tip, left, right]))

    def _paint_points(self, painter: QPainter) -> None:
        for node in self._visible_nodes:
            sp = self._world_to_screen(node.point.east_m, node.point.north_m)
            is_selected = node.point.relative_path in self._selected_paths
            is_hovered = node.point.relative_path == self._hovered_path
            radius = 5.5 if is_selected else (5.0 if is_hovered else 4.0)

            fill = QColor(node.color)
            if node.status == PhotoStatus.REJECTED:
                fill.setAlpha(155)

            if is_selected:
                painter.setPen(QPen(QColor("#ffffff"), 2.0))
                painter.setBrush(Qt.NoBrush)
                painter.drawEllipse(sp, radius + 3.0, radius + 3.0)
            elif is_hovered:
                painter.setPen(QPen(QColor("#38bdf8"), 1.6))
                painter.setBrush(Qt.NoBrush)
                painter.drawEllipse(sp, radius + 2.5, radius + 2.5)

            border_color = (
                QColor("#f59e0b") if node.point.is_outlier else QColor("#0b0f14")
            )
            painter.setPen(QPen(border_color, 1.4 if node.point.is_outlier else 1.0))
            painter.setBrush(fill)
            painter.drawEllipse(sp, radius, radius)

            if node.status == PhotoStatus.REJECTED:
                painter.setPen(QPen(QColor("#ffffff"), 1.3))
                painter.drawLine(
                    QPointF(sp.x() - 2.6, sp.y() - 2.6),
                    QPointF(sp.x() + 2.6, sp.y() + 2.6),
                )
                painter.drawLine(
                    QPointF(sp.x() + 2.6, sp.y() - 2.6),
                    QPointF(sp.x() - 2.6, sp.y() + 2.6),
                )

    def _paint_scale_bar(self, painter: QPainter) -> None:
        target_px = 110.0
        bar_m = nice_metric_step(target_px / self._px_per_m)
        bar_px = bar_m * self._px_per_m
        if bar_px < 24.0:
            bar_m *= 2.0
            bar_px = bar_m * self._px_per_m
        elif bar_px > 200.0:
            bar_m *= 0.5
            bar_px = bar_m * self._px_per_m

        x0 = 16.0
        y0 = float(self.height()) - 28.0
        painter.setPen(QPen(QColor("#e2e8f0"), 2.0))
        painter.drawLine(QPointF(x0, y0), QPointF(x0 + bar_px, y0))
        painter.drawLine(QPointF(x0, y0 - 4.0), QPointF(x0, y0 + 4.0))
        painter.drawLine(QPointF(x0 + bar_px, y0 - 4.0), QPointF(x0 + bar_px, y0 + 4.0))

        painter.setPen(QColor("#e2e8f0"))
        painter.drawText(QPointF(x0, y0 - 7.0), format_distance_fr(bar_m))

    def _paint_north_arrow(self, painter: QPainter) -> None:
        cx = float(self.width()) - 26.0
        cy = 34.0
        painter.setPen(QPen(QColor("#94a3b8"), 1.2))
        painter.setBrush(QColor("#1e293b"))
        painter.drawEllipse(QPointF(cx, cy), 15.0, 15.0)
        arrow = QPolygonF(
            [
                QPointF(cx, cy - 10.0),
                QPointF(cx + 4.5, cy + 4.0),
                QPointF(cx, cy + 1.0),
                QPointF(cx - 4.5, cy + 4.0),
            ]
        )
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#e2e8f0"))
        painter.drawPolygon(arrow)
        painter.setPen(QColor("#e2e8f0"))
        font = painter.font()
        font.setPointSize(8)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(QRectF(cx - 10.0, cy + 15.0, 20.0, 14.0), Qt.AlignCenter, "N")

    def _paint_selection_box(self, painter: QPainter) -> None:
        rect = QRectF(self._drag_origin, self._drag_current).normalized()
        painter.setPen(QPen(QColor("#38bdf8"), 1.2, Qt.DashLine))
        painter.setBrush(QColor(56, 189, 248, 35))
        painter.drawRect(rect)


class PhotoGpsMapView(QWidget):
    """Panneau complet de la vue Carte GPS (barre d'outils, canevas, pied)."""

    selectionChanged = Signal(list)
    rejectionRequested = Signal(list, bool)
    showInTableRequested = Signal(str)
    showInGalleryRequested = Signal(str)
    showInTimelineRequested = Signal(str)
    statusMessage = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._proxy: QAbstractProxyModel | None = None
        self._source_model = None
        self._rejections_locked_override = False

        self._photos_by_path: dict[str, PhotoRecord] = {}
        self._visible_photos: tuple[PhotoRecord, ...] = ()
        self._statuses: dict[str, PhotoStatus] = {}
        self._severities: dict[str, Severity] = {}
        self._source_path: Path | None = None

        self._base_projection: GpsProjectionResult = project_photos(())
        self._projection: GpsProjectionResult = self._base_projection

        self._build_ui()
        self._connect_signals()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        row1.addWidget(QLabel("Couleur :"))
        self.color_combo = QComboBox()
        self.color_combo.addItems(list(_COLOR_MODES))
        row1.addWidget(self.color_combo)

        row1.addWidget(QLabel("Palette :"))
        self.palette_combo = QComboBox()
        self.palette_combo.addItems(list(_PALETTES.keys()))
        row1.addWidget(self.palette_combo)

        self.track_checkbox = QCheckBox("Trajectoire")
        self.track_checkbox.setChecked(True)
        row1.addWidget(self.track_checkbox)

        self.grid_checkbox = QCheckBox("Grille métrique")
        self.grid_checkbox.setChecked(True)
        row1.addWidget(self.grid_checkbox)

        self.hide_rejected_checkbox = QCheckBox("Masquer rejetées")
        row1.addWidget(self.hide_rejected_checkbox)

        self.include_outliers_checkbox = QCheckBox("Inclure points éloignés")
        self.include_outliers_checkbox.setEnabled(False)
        row1.addWidget(self.include_outliers_checkbox)

        row1.addStretch(1)

        self.fit_button = QPushButton("Recentrer")
        row1.addWidget(self.fit_button)

        self.export_button = QPushButton("Exporter PNG")
        row1.addWidget(self.export_button)

        layout.addLayout(row1)

        self.canvas = _GpsMapCanvas(
            self._is_rejections_locked,
            self,
            lock_reason_getter=self._lock_reason,
        )
        layout.addWidget(self.canvas, 1)

        self.footer = QWidget(self)
        footer_layout = QHBoxLayout(self.footer)
        footer_layout.setContentsMargins(4, 2, 4, 2)
        footer_layout.setSpacing(12)

        self.stats_label = QLabel("0 photographie géolocalisée.")
        self.stats_label.setStyleSheet("color: #9aa3b2;")
        footer_layout.addWidget(self.stats_label)

        self.legend_label = QLabel("")
        self.legend_label.setTextFormat(Qt.RichText)
        footer_layout.addWidget(self.legend_label, 1)

        self.dataset_label = QLabel("")
        self.dataset_label.setStyleSheet("color: #9aa3b2;")
        self.dataset_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        footer_layout.addWidget(self.dataset_label)

        layout.addWidget(self.footer)

    def _connect_signals(self) -> None:
        self.color_combo.currentIndexChanged.connect(
            lambda: self._rebuild_scene(preserve_view=True)
        )
        self.palette_combo.currentIndexChanged.connect(
            lambda: self._rebuild_scene(preserve_view=True)
        )
        self.track_checkbox.toggled.connect(self.canvas.set_show_track)
        self.grid_checkbox.toggled.connect(self.canvas.set_show_grid)
        self.hide_rejected_checkbox.toggled.connect(self.canvas.set_hide_rejected)
        self.include_outliers_checkbox.toggled.connect(
            self.canvas.set_include_outliers
        )
        self.fit_button.clicked.connect(self.canvas.fit_view)
        self.export_button.clicked.connect(self.export_png)

        self.canvas.selectionChanged.connect(self.selectionChanged)
        self.canvas.rejectionRequested.connect(self.rejectionRequested)
        self.canvas.showInTableRequested.connect(self.showInTableRequested)
        self.canvas.showInGalleryRequested.connect(self.showInGalleryRequested)
        self.canvas.showInTimelineRequested.connect(self.showInTimelineRequested)

    # ------------------------------------------------------- Liaison modèle / rapport
    def set_model(self, proxy: QAbstractProxyModel) -> None:
        """Lie la carte GPS au ``PhotoFilterProxy`` de ``ResultsPanel``."""
        self._proxy = proxy
        self._source_model = proxy.sourceModel()
        for signal in (
            proxy.modelReset,
            proxy.layoutChanged,
            proxy.rowsInserted,
            proxy.rowsRemoved,
        ):
            signal.connect(lambda *_args: self.sync_from_proxy(preserve_view=True))
        if self._source_model is not None:
            self._source_model.dataChanged.connect(
                lambda *_args: self.sync_statuses_from_model()
            )

    def set_report(self, report: DatasetReport) -> None:
        """Installe le rapport complet (ancre l'origine locale du dataset)."""
        self._photos_by_path = {p.relative_path: p for p in report.photos}
        self._base_projection = project_photos(report.photos)
        self._severities = self._extract_severities(report)
        self.set_source_path(report.source_path)
        if self._proxy is not None:
            self.sync_from_proxy(preserve_view=False)
        else:
            self._visible_photos = report.photos
            self._projection = self._base_projection
            self._sync_outlier_toggle()
            self._rebuild_scene(preserve_view=False)

    def set_data(
        self,
        photos: Sequence[PhotoRecord],
        *,
        statuses: Mapping[str, PhotoStatus] | None = None,
        severities: Mapping[str, Severity] | None = None,
        source_path: Path | None = None,
        preserve_view: bool = False,
    ) -> None:
        """Alimentation directe (pratique en utilisation autonome / tests)."""
        self._photos_by_path = {p.relative_path: p for p in photos}
        self._visible_photos = tuple(photos)
        self._statuses = dict(statuses) if statuses is not None else {}
        self._severities = dict(severities) if severities is not None else {}
        if source_path is not None:
            self.set_source_path(source_path)
        self._base_projection = project_photos(self._visible_photos)
        self._projection = self._base_projection
        self._sync_outlier_toggle()
        self._rebuild_scene(preserve_view=preserve_view)

    def sync_from_proxy(self, *, preserve_view: bool = True) -> None:
        """Filtre la projection selon les lignes visibles dans ``self._proxy``."""
        if self._proxy is None or not self._photos_by_path:
            return
        source_model = self._proxy.sourceModel()
        if source_model is None or not hasattr(source_model, "relative_path"):
            return

        filtered_photos: list[PhotoRecord] = []
        statuses: dict[str, PhotoStatus] = {}
        has_status_fn = hasattr(source_model, "status_code")

        for row in range(self._proxy.rowCount()):
            source_index = self._proxy.mapToSource(self._proxy.index(row, 0))
            rel_path = source_model.relative_path(source_index.row())
            if not rel_path:
                continue
            photo = self._photos_by_path.get(rel_path)
            if photo is None:
                continue
            filtered_photos.append(photo)
            if has_status_fn:
                code = source_model.status_code(rel_path)
                if code:
                    statuses[rel_path] = PhotoStatus(code)

        self._visible_photos = tuple(filtered_photos)
        self._statuses = statuses
        self._projection = filter_projection(self._base_projection, filtered_photos)
        self._sync_outlier_toggle()
        self._rebuild_scene(preserve_view=preserve_view)

    def sync_statuses_from_model(self) -> None:
        """Rafraîchit uniquement les statuts après modification sans recalculer ENU."""
        if self._proxy is None or not self._visible_photos:
            return
        source_model = self._proxy.sourceModel()
        if source_model is None or not hasattr(source_model, "status_code"):
            return
        statuses: dict[str, PhotoStatus] = {}
        for photo in self._visible_photos:
            code = source_model.status_code(photo.relative_path)
            if code:
                statuses[photo.relative_path] = PhotoStatus(code)
        self._statuses = statuses
        self._rebuild_scene(preserve_view=True)

    def set_source_path(self, source_path: Path | None) -> None:
        self._source_path = Path(source_path) if source_path is not None else None
        self.dataset_label.setText(self._source_path.name if self._source_path else "")

    def set_rejections_locked(self, locked: bool) -> None:
        self._rejections_locked_override = locked

    def _lock_reason(self) -> str | None:
        proxy_reason = model_lock_reason(self._proxy)
        if proxy_reason is not None:
            return proxy_reason
        if self._rejections_locked_override:
            return LOCK_REASON_DUPLICATES
        return None

    def _is_rejections_locked(self) -> bool:
        return self._lock_reason() is not None

    def fit_view(self) -> None:
        self.canvas.fit_view()

    def select_path(self, relative_path: str) -> bool:
        """Sélectionne et centre la photographie si elle possède des coordonnées GPS."""
        if relative_path not in self._projection.points_by_path:
            return False
        if (
            self.hide_rejected_checkbox.isChecked()
            and self._statuses.get(relative_path) == PhotoStatus.REJECTED
        ):
            self.hide_rejected_checkbox.setChecked(False)
        self.canvas.select_paths([relative_path], center=True)
        self.selectionChanged.emit(self.selected_paths())
        return True

    def set_selected_paths(
        self, paths: Sequence[str], *, center: bool = False
    ) -> None:
        """Applique une sélection externe silencieuse (sous-ensemble projeté)."""
        self.canvas.select_paths(paths, center=center)

    def selected_paths(self) -> list[str]:
        return self.canvas.selected_paths()

    def clear_selection(self) -> None:
        self.canvas.select_paths(())

    def clear(self) -> None:
        self._photos_by_path.clear()
        self._visible_photos = ()
        self._statuses.clear()
        self._severities.clear()
        self._source_path = None
        self._base_projection = project_photos(())
        self._projection = self._base_projection
        self.dataset_label.setText("")
        self.include_outliers_checkbox.setChecked(False)
        self.include_outliers_checkbox.setEnabled(False)
        self.canvas.select_paths(())
        self._rebuild_scene(preserve_view=False)

    # -------------------------------------------------------- Couleurs & légende
    @staticmethod
    def _extract_severities(report: DatasetReport) -> dict[str, Severity]:
        rank = {lvl: idx for idx, lvl in enumerate(SEVERITY_ORDER)}
        severities: dict[str, Severity] = {}
        for finding in report.findings:
            if rule_category(finding.rule_id) is RuleCategory.PROFILE:
                continue
            for path in finding.affected_files:
                prev = severities.get(path)
                if prev is None or rank[finding.severity.value] < rank[prev.value]:
                    severities[path] = finding.severity
        return severities

    def _sync_outlier_toggle(self) -> None:
        has_outliers = self._projection.outlier_count > 0
        self.include_outliers_checkbox.setEnabled(has_outliers)
        if not has_outliers:
            self.include_outliers_checkbox.setChecked(False)

    def _rebuild_scene(self, *, preserve_view: bool) -> None:
        mode = self.color_combo.currentText()
        palette = self.palette_combo.currentText()
        self.palette_combo.setEnabled(
            mode in ("Altitude", "Chronologie", "Appareil", "Focale")
        )

        chrono_ranks = self._build_chronology_ranks()
        categories = self._build_category_colors(mode, palette)

        nodes: list[_RenderedNode] = []
        for pt in self._projection.points:
            photo = self._photos_by_path.get(pt.relative_path)
            if photo is None:
                continue
            status = self._statuses.get(pt.relative_path, PhotoStatus.TO_REVIEW)
            severity = self._severities.get(pt.relative_path)
            rank = chrono_ranks.get(pt.relative_path)
            color = self._color_for_point(
                mode=mode,
                palette=palette,
                point=pt,
                photo=photo,
                status=status,
                severity=severity,
                chrono_rank=rank,
                chrono_total=len(chrono_ranks),
                categories=categories,
            )
            nodes.append(
                _RenderedNode(
                    point=pt,
                    photo=photo,
                    status=status,
                    severity=severity,
                    color=color,
                )
            )

        self.canvas.set_scene(
            self._projection, tuple(nodes), preserve_view=preserve_view
        )
        self._update_footer(mode, categories)

    def _build_chronology_ranks(self) -> dict[str, int]:
        ranks: dict[str, int] = {}
        idx = 0
        for segment in self._projection.track_segments:
            for rel_path in segment:
                if rel_path not in ranks:
                    ranks[rel_path] = idx
                    idx += 1
        return ranks

    def _build_category_colors(self, mode: str, palette: str) -> dict[str, QColor]:
        if mode not in ("Appareil", "Focale"):
            return {}
        keys: list[str] = []
        seen: set[str] = set()
        for photo in self._visible_photos:
            if photo.relative_path not in self._projection.points_by_path:
                continue
            key = self._category_key(mode, photo)
            if key not in seen:
                seen.add(key)
                keys.append(key)
        keys.sort()
        total = max(len(keys) - 1, 1)
        return {
            key: (
                QColor(_MUTED_HEX)
                if key in ("Aucun appareil", "Non renseignée")
                else _interpolate_palette(palette, idx / total)
            )
            for idx, key in enumerate(keys)
        }

    @staticmethod
    def _category_key(mode: str, photo: PhotoRecord) -> str:
        if mode == "Appareil":
            return photo.camera_label or "Aucun appareil"
        if photo.focal_length_mm is None:
            return "Non renseignée"
        return f"{photo.focal_length_mm:.0f}\u00a0mm"

    def _color_for_point(
        self,
        *,
        mode: str,
        palette: str,
        point: ProjectedPoint,
        photo: PhotoRecord,
        status: PhotoStatus,
        severity: Severity | None,
        chrono_rank: int | None,
        chrono_total: int,
        categories: Mapping[str, QColor],
    ) -> QColor:
        if mode == "Statut":
            return _STATUS_COLORS[status]
        if mode == "Niveau":
            if severity is None:
                return QColor("#22c55e")
            return _SEVERITY_COLORS[severity]
        if mode == "Altitude":
            min_a = self._projection.min_altitude_m
            max_a = self._projection.max_altitude_m
            if point.altitude_m is None or min_a is None or max_a is None:
                return QColor(_MUTED_HEX)
            if math.isclose(max_a, min_a):
                return _interpolate_palette(palette, 0.5)
            return _interpolate_palette(
                palette, (point.altitude_m - min_a) / (max_a - min_a)
            )
        if mode == "Chronologie":
            if chrono_rank is None or chrono_total <= 1:
                return QColor(_MUTED_HEX)
            return _interpolate_palette(palette, chrono_rank / (chrono_total - 1))
        key = self._category_key(mode, photo)
        return categories.get(key, QColor(_MUTED_HEX))

    def _update_footer(
        self, mode: str, categories: Mapping[str, QColor]
    ) -> None:
        proj = self._projection
        if not proj.has_points:
            self.stats_label.setText(
                f"0 / {proj.total_photos} photographie(s) géolocalisée(s)."
            )
            self.legend_label.setText("")
            return

        parts = [
            f"{proj.plotted_count} / {proj.total_photos} photos GPS",
            (
                f"emprise {format_distance_fr(proj.cluster_span_east_m)} × "
                f"{format_distance_fr(proj.cluster_span_north_m)}"
            ),
        ]
        if proj.min_altitude_m is not None and proj.max_altitude_m is not None:
            parts.append(
                f"alt. {proj.min_altitude_m:.1f}–{proj.max_altitude_m:.1f}\u00a0m"
            )
        if proj.outlier_count > 0:
            parts.append(f"{proj.outlier_count} point(s) éloigné(s)")
        self.stats_label.setText(" · ".join(parts))

        if mode == "Statut":
            chips = [
                ("#22c55e", "Conservée"),
                ("#ef4444", "Rejetée"),
                ("#6b7280", "Non exploitable"),
            ]
        elif mode == "Niveau":
            chips = [
                (_SEVERITY_COLORS[Severity(lvl)].name(), SEVERITY_LABELS[lvl])
                for lvl in SEVERITY_ORDER
            ] + [("#22c55e", "Aucun signalement")]
        elif mode in ("Appareil", "Focale"):
            chips = [
                (col.name(), label)
                for label, col in list(categories.items())[:5]
            ]
        else:
            pal = self.palette_combo.currentText()
            chips = [
                (_interpolate_palette(pal, 0.0).name(), "Début / bas"),
                (_interpolate_palette(pal, 1.0).name(), "Fin / haut"),
            ]
        self.legend_label.setText(
            " &nbsp; ".join(
                f"<span style='color:{c};'>●</span> {html_escape(lbl)}"
                for c, lbl in chips
            )
        )

    # -------------------------------------------------------------- Export PNG
    def export_png(self) -> None:
        default_dir = (
            str(self._source_path / "carte_gps.png")
            if self._source_path is not None
            else "carte_gps.png"
        )
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Exporter la carte GPS en PNG",
            default_dir,
            "Images PNG (*.png)",
        )
        if not file_path:
            return
        dpr = 2.0
        w = max(self.canvas.width(), self.footer.width(), 800)
        ch = max(self.canvas.height(), 420)
        fh = max(self.footer.height(), self.footer.sizeHint().height(), 24)
        pixmap = QPixmap(int(w * dpr), int((ch + fh) * dpr))
        pixmap.setDevicePixelRatio(dpr)
        pixmap.fill(_BG_COLOR)
        painter = QPainter(pixmap)
        try:
            self.canvas.render(painter, QPoint(0, 0))
            self.footer.render(painter, QPoint(0, ch))
        finally:
            painter.end()

        if pixmap.save(file_path, "PNG"):
            self.statusMessage.emit(f"Carte GPS exportée : {file_path}")
        else:
            QMessageBox.warning(
                self,
                "Export PNG",
                f"Impossible d'enregistrer l'image : {file_path}",
            )