"""Frise temporelle interactive de la vue des résultats.

Révèle la structure de capture (sessions, trous de couverture, rafales)
et permet le tri par sélection. Deux échelles : temps réel et temps compressé
(Δt^0,35). Le couple « Fenêtre » / « Position » permet de zoomer puis de
parcourir la frise.

Couplages documentés :
- Lit ``findings_for_path`` / ``severity_for_path`` (avec repli sur
  ``_severity_by_photo``) sur ``PhotoTableModel`` et ``lock_reason`` sur
  ``PhotoFilterProxy`` (via ``model_lock_reason``, avec repli sur
  ``rejections_locked``).
- Le menu contextuel émet ``rejectionRequested(chemins, rejeté)`` par lot
  (``ResultsPanel._set_rejection`` met à jour le store puis le modèle via
  ``model.set_status_codes()`` sans réémettre ``rejectionToggled``),
  ``showInTableRequested(chemin)``,
  ``showInGalleryRequested(chemin)`` et ``showInGpsMapRequested(chemin)``
  pour une sélection unique (ce dernier exige une photographie géolocalisée).
- En l'absence de ``set_source_path()`` explicite, ``_resolved_dataset_name()``
  recherche ``PhotoGalleryView`` dans la fenêtre parente pour lire
  ``gallery._source_path``.
"""
from __future__ import annotations

import html
import math
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from PySide6.QtCore import (
    QByteArray,
    QDir,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    QStandardPaths,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QImage,
    QImageWriter,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRegion,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QDoubleSpinBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from core.models import SEVERITY_LABELS, SEVERITY_ORDER, is_naive_datetime
from core.time_range import (
    AWARE_BASE,
    NAIVE_BASE,
    SESSION_MIN_GAP_SECONDS,
    adaptive_session_gaps_by_base,
    format_duration,
    format_temporal_axis,
    format_time_range_span,
    refine_with_subsec,
    temporal_axis_seconds,
    temporal_base,
)
from gui import CONTEXT_MENU_QSS
from gui.gps_projection import is_valid_lat_lon
from gui.photo_detail import SEVERITY_COLORS
from gui.results_view import (
    STATUS_GROUP_LABELS,
    STATUS_GROUP_OF_CODE,
    PhotoGalleryView,
    display_status_label,
)
from gui.ui_helpers import _CompactPopupComboBox
from gui.workflow_state import (
    LOCK_REASON_DUPLICATES,
    lock_reason_menu_label,
    lock_reason_tooltip,
    model_lock_reason,
)
from rules.base_rule import normalize_text_key
from rules.messages import fr_number

_TIMELINE_PALETTE = (
    "#4cc9f0", "#f72585", "#9d4edd", "#ff9e00", "#06d6a0", "#ffd60a", "#ef476f", "#118ab2",
)

_TIMELINE_SHAPES = ("circle", "square", "triangle", "diamond", "bar", "cross", "dot", "chevron")

_TIMELINE_STATUS_COLORS = {"conserved": "#22c55e", "rejected": "#ef4444", "unusable": "#6b7280"}

_COMPRESSED_EXPONENT = 0.35
_MIN_GAP_THRESHOLD_S = 0.5
_DEFAULT_SESSION_MINUTES = int(SESSION_MIN_GAP_SECONDS // 60)
_DEFAULT_SESSION_MAX_MINUTES = 1440
_MIN_TICK_SPACING_PX = 52
_MARK_HEIGHT_PX = 98
_SELECTED_MARK_HEIGHT_FACTOR = 1.10
_ZOOM_WHEEL_BASE = 1.18
_FULL_SPAN_EPSILON = 0.999
_HIT_RADIUS_PX = 7.0
_MIN_SESSION_LABEL_WIDTH_PX = 48


@contextmanager
def _painter_scope(device):
    painter = QPainter(device)
    try:
        yield painter
    finally:
        if painter.isActive():
            painter.end()


def _photo_time(record) -> tuple[str, float] | None:
    """Base et coordonnée d'axe de la prise de vue, ou ``None`` si absente/invalide.

    Une date naïve est exprimée en heure murale (sans fuseau local ni règle
    d'heure d'été), une date offset-aware en instant UTC réel ; la
    sous-seconde EXIF est intégrée comme dans ``core/time_range.py``. Les
    valeurs numériques ou ISO sont tolérées par héritage : un nombre est un
    epoch absolu (base avec fuseau), une chaîne ISO naïve reste sans fuseau.
    """
    value = getattr(record, "datetime_original", None)
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, datetime):
        if isinstance(value, (int, float)):
            seconds = float(value)
            if not math.isfinite(seconds):
                return None
            return (AWARE_BASE, seconds)
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        else:
            stamp = getattr(value, "timestamp", None)
            if not callable(stamp):
                return None
            try:
                seconds = float(stamp())
            except (OverflowError, OSError, ValueError):
                return None
            if not math.isfinite(seconds):
                return None
            return (AWARE_BASE, seconds)
    moment = refine_with_subsec(value, getattr(record, "subsec", None))
    return (temporal_base(moment), temporal_axis_seconds(moment))


def _fmt_span(seconds: float) -> str:
    """Formate une durée (« trou ») comme la carte « Plage temporelle ».

    Délègue à ``core.time_range.format_duration`` : secondes entières sous
    90 s, minutes arrondies, puis heures avec minutes sur deux chiffres.
    Retourne « — » pour une valeur non numérique ou non finie.
    """
    return format_duration(seconds)


def _fmt_time_span(start_seconds: float, end_seconds: float, *, aware: bool = False) -> str:
    """Formate la plage du pied de frise comme la carte « Plage temporelle ».

    Les coordonnées d'axe sont converties en instants UTC (heure murale
    restituée pour la base naïve, instant réel pour la base avec fuseau) ;
    la mention ``UTC`` n'est ajoutée qu'une fois, à la fin de la plage.
    """
    try:
        start = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(
            seconds=float(start_seconds)
        )
        end = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(
            seconds=float(end_seconds)
        )
    except (OverflowError, TypeError, ValueError):
        return "—"
    return format_time_range_span(start, end, suffix=" UTC" if aware else "")


def _session_band_label(session_number: int, count: int, total_sessions: int) -> str:
    """Libellé de bande de session : numéro, effectif et total des sessions."""
    unit = "photo" if count <= 1 else "photos"
    total_unit = "session" if total_sessions <= 1 else "sessions"
    return (
        f"Session {session_number}  ·  {count} {unit}  ·  "
        f"Total {total_sessions} {total_unit}"
    )


def _fmt_axis(seconds: float, strftime_format: str) -> str:
    """Formatage UTC d'une coordonnée d'axe (heure murale restituée pour le naïf).

    Protégé : une date EXIF aberrante affiche « — » au lieu de faire planter
    le rendu de la frise, du tooltip ou des graduations. Ne dépend jamais du
    fuseau local du poste.
    """
    return format_temporal_axis(seconds, strftime_format)


def _format_offset(offset: timedelta) -> str:
    """Décalage horaire EXIF au format ``+HH:MM`` / ``-HH:MM``."""
    total_minutes = int(round(offset.total_seconds() / 60))
    sign = "+" if total_minutes >= 0 else "-"
    hours, minutes = divmod(abs(total_minutes), 60)
    return f"{sign}{hours:02d}:{minutes:02d}"


def _fmt_tick(epoch: float, span: float, *, aware: bool = False) -> str:
    if span < 180:
        text = _fmt_axis(epoch, "%H:%M:%S")
    elif span < 172800:
        text = _fmt_axis(epoch, "%H:%M")
    elif span < 2592000:
        text = _fmt_axis(epoch, "%d/%m %H:%M")
    else:
        text = _fmt_axis(epoch, "%d/%m/%y")
    if aware and text != "—":
        text += " UTC"
    return text


def _entry_moment_text(entry) -> str:
    """Date/heure de l'infobulle selon la base de l'entrée.

    Sans fuseau : heure murale du boîtier telle quelle. Avec fuseau : heure
    EXIF locale avec son décalage, suivie de l'instant UTC réel.
    """
    axis_text = _fmt_axis(entry["t"], "%d/%m/%Y %H:%M:%S")
    if entry.get("base") != AWARE_BASE:
        return axis_text
    utc_text = f"{axis_text} UTC" if axis_text != "—" else axis_text
    original = getattr(entry["record"], "datetime_original", None)
    if isinstance(original, datetime) and not is_naive_datetime(original):
        offset = original.utcoffset()
        if offset is not None:
            return (
                f"{original.strftime('%d/%m/%Y %H:%M:%S')} "
                f"{_format_offset(offset)} ({utc_text})"
            )
    return utc_text


def _focal_key(record) -> float:
    raw = getattr(record, "focal_length_mm", None)
    if raw is None or isinstance(raw, bool):
        return 0.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value) or value <= 0.0:
        return 0.0
    return round(value, 1)


def _camera_key(record) -> str:
    """Clé d'appareil normalisée (casse et espaces fusionnés, comme le profil)."""
    label = getattr(record, "camera_label", None)
    return normalize_text_key(label) if label else "—"


def _entry_severity(model, relative_path: str) -> str:
    if hasattr(model, "findings_for_path") and hasattr(model, "severity_for_path"):
        if not model.findings_for_path(relative_path):
            return ""
        return model.severity_for_path(relative_path)
    severity_map = getattr(model, "_severity_by_photo", None)
    if isinstance(severity_map, Mapping):
        return severity_map.get(relative_path, "")
    return ""


class _TimelineCanvas(QWidget):
    """Zone dessinée : sessions, trous, rafales, marques, axe, sélection."""

    def __init__(self, owner: PhotoTimelineView) -> None:
        super().__init__(owner)
        self._owner = owner
        self.setMinimumHeight(280)
        self.setMouseTracking(True)
        self._hover = -1
        self._band_start = None
        self._band_end = None
        self._pan_anchor = None
        self._plot = QRect()
        self._baseline = 0

    def sizeHint(self) -> QSize:
        return QSize(900, 320)

    def _x_of(self, position: float) -> float:
        owner = self._owner
        span = max(1e-9, owner._view1 - owner._view0)
        return self._plot.left() + (position - owner._view0) / span * self._plot.width()

    def _pos_of(self, x: float) -> float:
        owner = self._owner
        if self._plot.width() <= 0:
            return (owner._view0 + owner._view1) / 2.0
        span = max(1e-9, owner._view1 - owner._view0)
        return owner._view0 + (x - self._plot.left()) / self._plot.width() * span

    def _cancel_interaction(self) -> None:
        had_band = self._band_start is not None or self._band_end is not None
        self._pan_anchor = None
        self._band_start = None
        self._band_end = None
        self.setCursor(Qt.ArrowCursor)
        if had_band:
            self.update()

    def _entry_at(self, x: float, y: float) -> int:
        owner = self._owner
        entries = owner._entries
        if not entries or self._plot.width() <= 0:
            return -1
        if not (self._plot.top() <= y <= self._baseline + 14):
            return -1
        span = max(1e-9, owner._view1 - owner._view0)
        tol_pos = ((_HIT_RADIUS_PX + 1.0) / self._plot.width()) * span
        target_pos = self._pos_of(x)
        lo = bisect_left(entries, target_pos - tol_pos, key=lambda e: e["pos"])
        hi = bisect_right(entries, target_pos + tol_pos, key=lambda e: e["pos"])
        best, best_distance = -1, _HIT_RADIUS_PX
        for index in range(lo, hi):
            entry = entries[index]
            if owner._hide_rejected and entry["status"] == "rejected":
                continue
            px = self._x_of(entry["pos"])
            if px < self._plot.left() - 2 or px > self._plot.right() + 2:
                continue
            distance = abs(px - x)
            if distance <= best_distance:
                best, best_distance = index, distance
        return best

    def paintEvent(self, event) -> None:
        with _painter_scope(self) as painter:
            self._paint_scene(painter)

    def _paint_scene(self, painter: QPainter) -> None:
        painter.setRenderHint(QPainter.Antialiasing)
        area = self.rect()
        painter.fillRect(area, QColor("#12141a"))
        painter.setPen(QPen(QColor("#2a2e38"), 1))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(area.adjusted(0, 0, -1, -1), 10, 10)
        owner = self._owner
        entries = owner._entries
        if not entries:
            painter.setPen(QColor("#9aa3b2"))
            message = "Aucune photographie datée dans la vue courante."
            if owner._undated:
                message += (
                    f"\n{len(owner._undated)} fichier(s) sans date EXIF : "
                    "impossible à placer sur l'axe."
                )
            off_note = owner._off_axis_note()
            if off_note:
                message += f"\n{off_note} (autre base non affichée)."
            painter.drawText(area, Qt.AlignCenter, message)
            return
        self._plot = QRect(
            area.left() + 25, area.top() + 30,
            max(40, area.width() - 45), max(60, area.height() - 86),
        )
        plot = self._plot
        self._baseline = plot.bottom() - 22
        gradient = QLinearGradient(plot.topLeft(), plot.bottomLeft())
        gradient.setColorAt(0.0, QColor("#191d25"))
        gradient.setColorAt(1.0, QColor("#101217"))
        painter.fillRect(plot, gradient)
        small = QFont(self.font())
        small.setPointSizeF(max(7.5, self.font().pointSizeF() - 1.5))
        if owner._show_sessions:
            for number, (first, last) in enumerate(owner._sessions):
                x0 = max(plot.left(), self._x_of(entries[first]["pos"]) - 6)
                x1 = min(plot.right(), self._x_of(entries[last]["pos"]) + 6)
                if x1 <= plot.left() or x0 >= plot.right():
                    continue
                session_number = (
                    owner._session_numbers[number]
                    if number < len(owner._session_numbers)
                    else number + 1
                )
                tint = (
                    QColor(76, 201, 240, 16)
                    if (session_number - 1) % 2 == 0
                    else QColor(157, 78, 221, 16)
                )
                painter.fillRect(QRectF(x0, plot.top(), x1 - x0, plot.height()), tint)
                if number > 0:
                    painter.setPen(QPen(QColor("#2a2e38"), 1, Qt.DashLine))
                    painter.drawLine(QPointF(x0, plot.top()), QPointF(x0, plot.bottom()))
                avail = x1 - x0 - 10
                if avail >= _MIN_SESSION_LABEL_WIDTH_PX:
                    count = last - first + 1
                    total_sessions = len(owner._session_choices) or len(owner._sessions)
                    painter.setPen(QColor("#8ab4ff"))
                    painter.setFont(small)
                    label = _session_band_label(session_number, count, total_sessions)
                    painter.drawText(
                        QRectF(x0 + 5, plot.top() + 3, avail, 15),
                        Qt.AlignLeft | Qt.AlignVCenter, label,
                    )
        if owner._show_gaps:
            for index, delta in owner._gaps:
                x0 = self._x_of(entries[index]["pos"])
                x1 = self._x_of(entries[index + 1]["pos"])
                if x1 <= plot.left() or x0 >= plot.right() or x1 - x0 < 2:
                    continue
                x0, x1 = max(plot.left(), x0), min(plot.right(), x1)
                zone = QRectF(x0, plot.top() + 20, x1 - x0, plot.height() - 20)
                painter.fillRect(zone, QColor(239, 68, 68, 26))
                painter.setPen(QPen(QColor(239, 68, 68, 70), 1))
                painter.save()
                painter.setClipRect(zone)
                hatch = x0 - zone.height()
                while hatch < x1:
                    painter.drawLine(
                        QPointF(hatch, zone.bottom()),
                        QPointF(hatch + zone.height(), zone.top()),
                    )
                    hatch += 9
                painter.restore()
                if x1 - x0 > 46:
                    painter.setPen(QColor("#fca5a5"))
                    painter.setFont(small)
                    painter.drawText(
                        zone.adjusted(2, 2, -2, -2),
                        Qt.AlignHCenter | Qt.AlignTop,
                        "trou " + _fmt_span(delta),
                    )
        height = owner._mark_height
        span_pos = max(1e-9, owner._view1 - owner._view0)
        margin_pos = (4.0 / max(1, plot.width())) * span_pos
        lo = bisect_left(entries, owner._view0 - margin_pos, key=lambda e: e["pos"])
        hi = bisect_right(entries, owner._view1 + margin_pos, key=lambda e: e["pos"])
        for index in range(lo, hi):
            entry = entries[index]
            if owner._hide_rejected and entry["status"] == "rejected":
                continue
            px = self._x_of(entry["pos"])
            if px < plot.left() - 3 or px > plot.right() + 3:
                continue
            color = QColor(owner.color_of(entry))
            selected = entry["path"] in owner._selection
            hovered = index == self._hover
            if entry["status"] == "rejected":
                color = color.darker(135)
            pen = QPen(color, 3.0 if selected else 2.0)
            pen.setCapStyle(Qt.RoundCap)
            painter.setPen(pen)
            mark_height = height * (_SELECTED_MARK_HEIGHT_FACTOR if selected else 1.0)
            top = self._baseline - mark_height
            painter.drawLine(QPointF(px, self._baseline), QPointF(px, top))
            owner.draw_shape(painter, px, top - 4, entry, color, selected)
            if hovered:
                painter.setPen(QPen(QColor(255, 255, 255, 60), 1, Qt.DotLine))
                painter.drawLine(QPointF(px, plot.top()), QPointF(px, plot.bottom()))
        if owner._show_bursts:
            for first, last in owner._bursts:
                x0 = self._x_of(entries[first]["pos"])
                x1 = self._x_of(entries[last]["pos"])
                if x1 <= plot.left() or x0 >= plot.right():
                    continue
                x0, x1 = max(plot.left(), x0), min(plot.right(), x1)
                y = self._baseline + 8
                painter.setPen(QPen(QColor("#f59e0b"), 2))
                painter.drawLine(QPointF(x0, y), QPointF(x1, y))
                painter.drawLine(QPointF(x0, y - 3), QPointF(x0, y + 3))
                painter.drawLine(QPointF(x1, y - 3), QPointF(x1, y + 3))
                if x1 - x0 > 34:
                    painter.setPen(QColor("#fbbf24"))
                    painter.setFont(small)
                    painter.drawText(
                        QRectF(x0, y + 2, x1 - x0, 14),
                        Qt.AlignCenter,
                        f"×{last - first + 1}",
                    )
        self._draw_axis_ticks(painter, plot, owner, entries)
        if self._band_start is not None and self._band_end is not None:
            x0, x1 = sorted((self._band_start, self._band_end))
            band = QRectF(x0, plot.top(), max(1, x1 - x0), plot.height())
            painter.fillRect(band, QColor(76, 201, 240, 40))
            painter.setPen(QPen(QColor("#4cc9f0"), 1))
            painter.drawRect(band)
        notes: list[str] = []
        if owner._undated:
            notes.append(f"{len(owner._undated)} sans date EXIF (hors axe)")
        off_note = owner._off_axis_note()
        if off_note:
            notes.append(off_note)
        if notes:
            painter.setPen(QColor("#f59e0b"))
            painter.setFont(small)
            painter.drawText(
                QRect(plot.left(), area.bottom() - 18, plot.width(), 16),
                Qt.AlignRight | Qt.AlignVCenter,
                " · ".join(notes),
            )

    def _draw_axis_ticks(
        self,
        painter: QPainter,
        plot: QRect,
        owner: PhotoTimelineView,
        entries: list[dict],
    ) -> None:
        painter.setPen(QPen(QColor("#3a4150"), 1))
        painter.drawLine(QPointF(plot.left(), plot.bottom()), QPointF(plot.right(), plot.bottom()))
        painter.setFont(self.font())
        lo = bisect_left(entries, owner._view0 - 1e-9, key=lambda e: e["pos"])
        hi = bisect_right(entries, owner._view1 + 1e-9, key=lambda e: e["pos"])
        visible = [
            e for e in entries[lo:hi]
            if not (owner._hide_rejected and e["status"] == "rejected")
        ]
        if not visible:
            return
        if len(visible) >= 2:
            visible_span = visible[-1]["t"] - visible[0]["t"]
        else:
            visible_span = (entries[-1]["t"] - entries[0]["t"]) * max(1e-9, owner._view1 - owner._view0)
        span_pos = max(1e-9, owner._view1 - owner._view0)
        ticks = min(8, len(visible))
        aware = owner._is_aware_view()
        half_width = 56 if aware else 40
        used: list[float] = []
        for step in range(ticks):
            position = owner._view0 + span_pos * (step / max(1, ticks - 1))
            idx = bisect_left(visible, position, key=lambda e: e["pos"])
            candidates = []
            if idx < len(visible):
                candidates.append(visible[idx])
            if idx > 0:
                candidates.append(visible[idx - 1])
            nearest = min(candidates, key=lambda e: abs(e["pos"] - position))
            px = self._x_of(nearest["pos"])
            if px < plot.left() - 1 or px > plot.right() + 1:
                continue
            if any(abs(px - u) < _MIN_TICK_SPACING_PX for u in used):
                continue
            used.append(px)
            painter.setPen(QPen(QColor("#3a4150"), 1))
            painter.drawLine(QPointF(px, plot.bottom()), QPointF(px, plot.bottom() + 4))
            painter.setPen(QColor("#9aa3b2"))
            painter.drawText(
                QRectF(px - half_width, plot.bottom() + 5, half_width * 2, 16),
                Qt.AlignCenter,
                _fmt_tick(nearest["t"], visible_span, aware=aware),
            )

    def mouseMoveEvent(self, event) -> None:
        position = event.position()
        if self._pan_anchor is not None:
            delta = (self._pan_anchor - position.x()) / max(1, self._plot.width())
            self._owner.pan(delta * (self._owner._view1 - self._owner._view0))
            self._pan_anchor = position.x()
            return
        if self._band_start is not None:
            self._band_end = position.x()
            self.update()
            return
        found = self._entry_at(position.x(), position.y())
        if found != self._hover:
            self._hover = found
            self.update()
        if found >= 0:
            self.setToolTip(self._owner.tooltip_of(self._owner._entries[found]))
            self.setCursor(Qt.PointingHandCursor)
        else:
            self.setToolTip("")
            self.setCursor(Qt.ArrowCursor)

    def mousePressEvent(self, event) -> None:
        position = event.position()
        if event.button() == Qt.MiddleButton or (
            event.button() == Qt.LeftButton and event.modifiers() & Qt.ShiftModifier
        ):
            self._band_start = None
            self._band_end = None
            self._pan_anchor = position.x()
            self.setCursor(Qt.ClosedHandCursor)
            return
        if event.button() == Qt.LeftButton:
            self._pan_anchor = None
            found = self._entry_at(position.x(), position.y())
            if found >= 0:
                self._owner.select_entry(found, bool(event.modifiers() & Qt.ControlModifier))
            else:
                self._band_start = position.x()
                self._band_end = position.x()
            return
        if event.button() == Qt.RightButton:
            self._cancel_interaction()
            found = self._entry_at(position.x(), position.y())
            self._owner.show_context_menu(found, self.mapToGlobal(position.toPoint()))

    def mouseReleaseEvent(self, event) -> None:
        if self._pan_anchor is not None and event.button() in (Qt.MiddleButton, Qt.LeftButton):
            self._pan_anchor = None
            self.setCursor(Qt.ArrowCursor)
            return
        if (
            event.button() == Qt.LeftButton
            and self._band_start is not None
            and self._band_end is not None
        ):
            x0, x1 = sorted((self._band_start, self._band_end))
            if x1 - x0 > 4:
                self._owner.select_range(x0, x1, bool(event.modifiers() & Qt.ControlModifier))
            self._band_start = None
            self._band_end = None
            self.update()

    def focusOutEvent(self, event) -> None:
        self._cancel_interaction()
        super().focusOutEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        self._owner.reset_view()

    def wheelEvent(self, event) -> None:
        steps = event.angleDelta().y() / 120.0
        if not steps or not self._owner._entries:
            event.ignore()
            return
        if self._plot.width() > 0:
            clamped_x = max(
                float(self._plot.left()),
                min(float(self._plot.right()), event.position().x()),
            )
            anchor = self._pos_of(clamped_x)
        else:
            anchor = (self._owner._view0 + self._owner._view1) / 2.0
        self._owner.zoom(_ZOOM_WHEEL_BASE ** (-steps), anchor)
        event.accept()


class PhotoTimelineView(QWidget):
    """Frise temporelle de la prise de vue, avec tri et sélection intégrés.

    Lit la structure temporelle : sessions (ruptures longues), trous de
    couverture (intervalles anormaux dans une session), rafales (prises
    très rapprochées). Partage le proxy du tableau et de la galerie.

    Deux échelles : temps réel (durée vraie) et temps compressé (Δt^0,35,
    ordre et monotonie conservés, rapports de durée déformés). Le couple
    « Fenêtre » / « Position » donne le zoom puis le parcours de la frise.
    """

    photoSelected = Signal(str)
    selectionChanged = Signal(list)
    rejectionRequested = Signal(list, bool)
    showInTableRequested = Signal(str)
    showInGalleryRequested = Signal(str)
    showInGpsMapRequested = Signal(str)

    #: Pas du curseur « Position » : assez fin pour ne pas sauter une
    #: demi-fenêtre à chaque cran lorsque le zoom est fort.
    _POSITION_STEPS = 2000

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._proxy = None
        self._entries: list[dict] = []
        self._undated: list[dict] = []
        self._by_path: dict[str, dict] = {}
        self._all_by_base: dict[str, list[dict]] = {NAIVE_BASE: [], AWARE_BASE: []}
        self._base_counts: dict[str, int] = {NAIVE_BASE: 0, AWARE_BASE: 0}
        self._active_base = NAIVE_BASE
        self._session_defaults: dict[str, int] = {}
        self._session_overrides: dict[str, int] = {}
        self._last_external_selection: tuple[str, ...] | None = None
        self._sessions: list[tuple[int, int]] = []
        self._gaps: list[tuple[int, float]] = []
        self._bursts: list[tuple[int, int]] = []
        self._selected_session: int | None = None
        self._session_choices: list[tuple[int, int]] = []
        self._session_numbers: list[int] = []
        self._session_by_path: dict[str, int] = {}
        self._camera_keys: list[str] = []
        self._focal_keys: list[float] = []
        self._camera_index: dict[str, int] = {}
        self._focal_index: dict[float, int] = {}
        self._camera_counts: Counter[str] = Counter()
        self._camera_labels: dict[str, str] = {}
        self._focal_counts: Counter[float] = Counter()
        self._selection: set[str] = set()
        self._view0, self._view1 = 0.0, 1.0
        # Hauteur des marques : constante de rendu (aucune donnée encodée).
        self._mark_height = _MARK_HEIGHT_PX
        self._show_sessions = True
        self._show_gaps = True
        self._show_bursts = True
        self._hide_rejected = False
        self._dataset_name = ""
        self._last_export_dir = ""
        # En mode sélection partagée (ResultsPanel), les purges internes liées à
        # la visibilité (filtre, « Masquer rejetées ») n'émettent pas
        # selectionChanged : la sélection globale est gérée par le panneau.
        self._shared_selection = False
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)
        first = QHBoxLayout()
        first.setSpacing(8)
        # Listes déroulantes compactes, comme la Carte GPS : le champ fermé et la
        # popup partagent la largeur du libellé le plus long (+ marge).
        self.base_mode = _CompactPopupComboBox()
        self.base_mode.setToolTip(
            "Base temporelle affichée sur la frise.\n"
            "Sans : photographies sans fuseau, placées à leur heure murale de "
            "boîtier (sans conversion ni règle d'heure d'été).\n"
            "Avec : photographies avec fuseau, placées à leur instant réel (UTC)."
        )
        self.session_mode = _CompactPopupComboBox()
        self.session_mode.addItem("Session : Toutes", -1)
        self.session_mode.setToolTip(
            "Vue par session : « Toutes » affiche la frise complète ; choisir une "
            "session isole ses photographies et recale l'axe sur sa durée."
        )
        self.color_mode = _CompactPopupComboBox()
        for label, key in (("Statut", "status"), ("Appareil", "camera"), ("Focale", "focal"),
                           ("Niveau", "severity"), ("GPS", "gps")):
            self.color_mode.addItem("Couleur : " + label, key)
        self.scale_mode = _CompactPopupComboBox()
        for label, key in (("Temps réel", "time"), ("Temps compressé", "compressed")):
            self.scale_mode.addItem("Échelle : " + label, key)
        self.scale_mode.setCurrentIndex(0)
        self.session_spin = QSpinBox()
        self.session_spin.setRange(1, _DEFAULT_SESSION_MAX_MINUTES)
        self.session_spin.setValue(_DEFAULT_SESSION_MINUTES)
        self.session_spin.setSuffix(" min")
        self.session_spin.setToolTip(
            "Coupure au-delà de cet intervalle = nouvelle session.\n"
            "Initialisé automatiquement par groupe (sans fuseau / avec fuseau) à "
            "max(30 min, 4 × intervalle médian haut) (arrondi à la minute), comme "
            "dans la Carte GPS et le rapport HTML.\n"
            "En cas de fuseaux mixtes, chaque groupe conserve son propre seuil "
            "adaptatif ; seul le groupe affiché est utilisé.\n"
            "Les modifications ici restent locales à la frise et ne changent pas "
            "le rapport."
        )
        self.gap_spin = QDoubleSpinBox()
        self.gap_spin.setRange(1.5, 60.0)
        self.gap_spin.setValue(4.0)
        self.gap_spin.setSingleStep(0.5)
        self.gap_spin.setPrefix("×")
        self.gap_spin.setToolTip(
            "Trou = intervalle supérieur à ce facteur × l'intervalle médian "
            "(médiane haute : à effectif pair, l'intervalle juste au-dessus du milieu)."
        )
        self.burst_spin = QDoubleSpinBox()
        self.burst_spin.setRange(0.05, 30.0)
        self.burst_spin.setValue(1.0)
        self.burst_spin.setSingleStep(0.1)
        self.burst_spin.setSuffix(" s")
        self.burst_spin.setToolTip("Rafale = photos espacées de moins de ce délai.")
        for widget in (self.base_mode, self.session_mode, self.color_mode,
                       self.scale_mode, self.session_spin, self.gap_spin,
                       self.burst_spin):
            first.addWidget(widget)
        first.addStretch(1)
        root.addLayout(first)
        second = QHBoxLayout()
        second.setSpacing(8)
        zoom_label = QLabel("Fenêtre")
        zoom_label.setStyleSheet("color: #9aa3b2;")
        self.zoom_slider = QSlider(Qt.Horizontal)
        self.zoom_slider.setRange(2, 100)
        self.zoom_slider.setValue(100)
        self.zoom_slider.setFixedWidth(110)
        self.zoom_slider.setInvertedAppearance(True)
        self.zoom_slider.setToolTip(
            "Largeur de la fenêtre affichée (zoom). Molette sur la frise : zoom."
        )
        position_label = QLabel("Position")
        position_label.setStyleSheet("color: #9aa3b2;")
        self.position_slider = QSlider(Qt.Horizontal)
        self.position_slider.setRange(0, self._POSITION_STEPS)
        self.position_slider.setValue(0)
        self.position_slider.setFixedWidth(110)
        # Actif seulement si la fenêtre est zoomée.
        self.position_slider.setEnabled(False)
        self.position_slider.setToolTip(
            "Déplace la fenêtre zoomée le long de la frise (gauche → droite). "
            "Shift+glisser ou bouton du milieu : déplacement à la souris."
        )
        self.sessions_check = QCheckBox("Sessions")
        self.sessions_check.setChecked(True)
        self.gaps_check = QCheckBox("Trous")
        self.gaps_check.setChecked(True)
        self.bursts_check = QCheckBox("Rafales")
        self.bursts_check.setChecked(True)
        self.hide_rejected_check = QCheckBox("Masquer rejetées")
        reset_button = QPushButton("Recentrer")
        reset_button.clicked.connect(self.reset_view)
        export_button = QPushButton("Exporter PNG")
        export_button.setProperty("accent", True)
        export_button.clicked.connect(self.export_png)
        for widget in (zoom_label, self.zoom_slider, position_label, self.position_slider,
                       self.sessions_check, self.gaps_check, self.bursts_check,
                       self.hide_rejected_check, reset_button, export_button):
            second.addWidget(widget)
        second.addStretch(1)
        root.addLayout(second)
        self.base_bar = QWidget(self)
        self.base_bar.setObjectName("timelineBaseBar")
        base_layout = QHBoxLayout(self.base_bar)
        base_layout.setContentsMargins(0, 0, 0, 0)
        base_layout.setSpacing(8)
        self.base_banner_label = QLabel(
            "Fuseaux mixtes : deux groupes non comparables, un seul axe à la fois."
        )
        self.base_banner_label.setWordWrap(True)
        self.base_banner_label.setStyleSheet(
            "color: #f59e0b; background: transparent;"
        )
        self.base_banner_label.setToolTip(
            "Les photos sans fuseau sont placées à leur heure murale de prise de vue "
            "(heure du boîtier), sans conversion de fuseau. Les photos avec fuseau "
            "sont placées à leur instant réel (UTC). Choisissez « Sans » ou « Avec » "
            "dans le bouton Fuseau pour afficher un groupe sur l'axe ; les photos de "
            "l'autre groupe restent hors axe."
        )
        base_layout.addWidget(self.base_banner_label, 1)
        self.base_bar.setVisible(False)
        root.addWidget(self.base_bar)
        self._canvas = _TimelineCanvas(self)
        root.addWidget(self._canvas, 1)
        self._footer_panel = QWidget(self)
        self._footer_panel.setObjectName("timelineFooter")
        self._footer_panel.setStyleSheet("#timelineFooter { background: transparent; }")
        footer_layout = QVBoxLayout(self._footer_panel)
        footer_layout.setContentsMargins(0, 0, 0, 0)
        footer_layout.setSpacing(4)
        self.stats_label = QLabel("—")
        self.stats_label.setWordWrap(True)
        self.stats_label.setStyleSheet("color: #e8eaf0; background: transparent;")
        footer_layout.addWidget(self.stats_label)
        legend_row = QHBoxLayout()
        legend_row.setContentsMargins(0, 0, 0, 0)
        legend_row.setSpacing(12)
        self.legend_label = QLabel("")
        self.legend_label.setWordWrap(True)
        self.legend_label.setStyleSheet("color: #9aa3b2; background: transparent;")
        self.dataset_label = QLabel("")
        self.dataset_label.setTextFormat(Qt.PlainText)
        self.dataset_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.dataset_label.setStyleSheet("color: #9aa3b2; background: transparent;")
        self.dataset_label.setVisible(False)
        legend_row.addWidget(self.legend_label, 1)
        legend_row.addWidget(self.dataset_label)
        footer_layout.addLayout(legend_row)
        root.addWidget(self._footer_panel)
        self.base_mode.currentIndexChanged.connect(self._on_base_selected)
        self.session_mode.currentIndexChanged.connect(self._on_session_selected)
        self.color_mode.currentIndexChanged.connect(self._on_appearance_changed)
        self.scale_mode.currentIndexChanged.connect(self._on_scale_changed)
        self.session_spin.valueChanged.connect(self._on_session_spin_changed)
        self.gap_spin.valueChanged.connect(self._on_structure_changed)
        self.burst_spin.valueChanged.connect(self._on_structure_changed)
        self.zoom_slider.valueChanged.connect(self._on_zoom_slider)
        self.position_slider.valueChanged.connect(self._on_position_slider)
        self.sessions_check.toggled.connect(self._on_toggle)
        self.gaps_check.toggled.connect(self._on_toggle)
        self.bursts_check.toggled.connect(self._on_toggle)
        self.hide_rejected_check.toggled.connect(self._on_toggle)

    @staticmethod
    def _extract_dir_name(path) -> str:
        source_path = Path(path)
        if source_path.name:
            return source_path.name
        try:
            resolved = source_path.resolve()
            if resolved.name:
                return resolved.name
        except OSError:
            pass
        return str(source_path)

    def set_source_path(self, path) -> None:
        """Racine du dataset dont le nom s'affiche sous la frise.

        ``None`` efface ce nom et active le repli sur la galerie.
        """
        if path is None:
            self._dataset_name = ""
        else:
            self._dataset_name = self._extract_dir_name(path)
        self._refresh_dataset_label()

    def set_dataset_name(self, name: str) -> None:
        """Nom affiché sous la frise ; vide = repli sur la galerie."""
        self._dataset_name = str(name or "").strip()
        self._refresh_dataset_label()

    def _resolved_dataset_name(self) -> str:
        if self._dataset_name:
            return self._dataset_name
        window = self.window()
        if window is not None and window is not self:
            for gallery in window.findChildren(PhotoGalleryView):
                source = getattr(gallery, "_source_path", None)
                if source is not None:
                    return self._extract_dir_name(source)
        return ""

    def _refresh_dataset_label(self) -> None:
        name = self._resolved_dataset_name()
        self.dataset_label.setText(name)
        self.dataset_label.setVisible(bool(name))

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._refresh_dataset_label()

    def _on_zoom_slider(self, value: int) -> None:
        center = (self._view0 + self._view1) / 2.0
        self._set_span(max(0.02, value / 100.0), center)

    def _on_position_slider(self, value: int) -> None:
        """Déplace la fenêtre à largeur fixe (bord gauche = valeur)."""
        span = self._view1 - self._view0
        start = (value / self._POSITION_STEPS) * max(0.0, 1.0 - span)
        self._view0, self._view1 = start, start + span
        self._canvas.update()

    def _sync_position_slider(self) -> None:
        """Reflète la fenêtre courante dans le curseur, sans réentrées."""
        span = self._view1 - self._view0
        movable = span < _FULL_SPAN_EPSILON
        self.position_slider.setEnabled(movable)
        self.position_slider.blockSignals(True)
        if movable:
            value = int(round(self._view0 / (1.0 - span) * self._POSITION_STEPS))
            self.position_slider.setValue(max(0, min(self._POSITION_STEPS, value)))
        else:
            self.position_slider.setValue(0)
        self.position_slider.blockSignals(False)

    def _on_toggle(self, _checked: bool) -> None:
        self._show_sessions = self.sessions_check.isChecked()
        self._show_gaps = self.gaps_check.isChecked()
        self._show_bursts = self.bursts_check.isChecked()
        self._hide_rejected = self.hide_rejected_check.isChecked()
        self._sync_selection()
        self._refresh_text()
        self._canvas.update()

    def _on_appearance_changed(self, *_args) -> None:
        self._refresh_text()
        self._canvas.update()

    def _on_scale_changed(self, *_args) -> None:
        self._compute_positions()
        self._canvas.update()

    def _on_structure_changed(self, *_args) -> None:
        self._rebuild_active_entries(reset_view=False)

    def set_model(self, proxy) -> None:
        if self._proxy is not None:
            for sig, slot in (
                (self._proxy.modelReset, self._on_model_reset),
                (self._proxy.rowsInserted, self._rebuild),
                (self._proxy.rowsRemoved, self._rebuild),
                (self._proxy.layoutChanged, self._rebuild),
                (self._proxy.dataChanged, self._on_data_changed),
            ):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
        self._proxy = proxy
        if proxy is not None:
            proxy.modelReset.connect(self._on_model_reset)
            proxy.rowsInserted.connect(self._rebuild)
            proxy.rowsRemoved.connect(self._rebuild)
            proxy.layoutChanged.connect(self._rebuild)
            proxy.dataChanged.connect(self._on_data_changed)
        self._on_model_reset()

    def _all_source_records(self) -> list:
        proxy = self._proxy
        if proxy is None:
            return []
        model = proxy.sourceModel()
        if model is None or not hasattr(model, "record"):
            return []
        records = []
        for row in range(model.rowCount()):
            record = model.record(row)
            if record is not None:
                records.append(record)
        return records

    @staticmethod
    def _default_session_minutes(photos: Sequence) -> dict[str, int]:
        gaps = adaptive_session_gaps_by_base(photos)
        return {
            base: max(
                1,
                int(round(float(gaps.get(base, SESSION_MIN_GAP_SECONDS)) / 60.0)),
            )
            for base in (NAIVE_BASE, AWARE_BASE)
        }

    def _sync_session_spin(self) -> bool:
        """Applique au spinbox le seuil (ou réglage manuel) de la base active."""
        base = self._active_base
        default_minutes = self._session_defaults.get(base, _DEFAULT_SESSION_MINUTES)
        minutes = self._session_overrides.get(base, default_minutes)
        max_minutes = max(_DEFAULT_SESSION_MAX_MINUTES, minutes, default_minutes)
        changed = (
            minutes != self.session_spin.value()
            or max_minutes != self.session_spin.maximum()
        )
        self.session_spin.blockSignals(True)
        try:
            self.session_spin.setMaximum(max_minutes)
            self.session_spin.setValue(minutes)
        finally:
            self.session_spin.blockSignals(False)
        return changed

    def _set_default_session_gap(self, photos: Sequence) -> bool:
        self._session_defaults = self._default_session_minutes(photos)
        self._session_overrides.clear()
        return self._sync_session_spin()

    def apply_default_session_gap(self, photos: Sequence) -> None:
        """Initialise les seuils adaptatifs par base (sans / avec fuseau) sur ``photos``."""
        if self._set_default_session_gap(photos):
            self._on_structure_changed()

    def _on_session_spin_changed(self, value: int) -> None:
        # Modification manuelle : mémorisée pour la seule base affichée.
        self._session_overrides[self._active_base] = int(value)
        self._on_structure_changed()

    def _is_aware_view(self) -> bool:
        return self._active_base == AWARE_BASE

    def _mixed_mode_active(self) -> bool:
        return (
            self._base_counts.get(NAIVE_BASE, 0) > 0
            and self._base_counts.get(AWARE_BASE, 0) > 0
        )

    def _off_axis_count(self) -> int:
        other = NAIVE_BASE if self._is_aware_view() else AWARE_BASE
        return len(self._all_by_base.get(other, ()))

    def _off_axis_summary(self) -> str:
        other = NAIVE_BASE if self._is_aware_view() else AWARE_BASE
        count = len(self._all_by_base.get(other, ()))
        if count <= 0:
            return ""
        label = "sans" if other == NAIVE_BASE else "avec"
        return f"{count} {label} fuseau"

    def _off_axis_note(self) -> str:
        summary = self._off_axis_summary()
        return f"{summary} hors axe" if summary else ""

    def _on_base_selected(self, index: int) -> None:
        if index < 0:
            return
        base = self.base_mode.itemData(index)
        if base in (NAIVE_BASE, AWARE_BASE):
            self._show_base(base)

    def _on_session_selected(self, index: int) -> None:
        if index < 0:
            return
        data = self.session_mode.itemData(index)
        selected = None if data in (None, -1) else int(data)
        if selected == self._selected_session:
            return
        self._selected_session = selected
        self._rebuild_active_entries(reset_view=True)

    def _show_base(self, base: str, *, reset_view: bool = True) -> None:
        if base not in (NAIVE_BASE, AWARE_BASE) or base == self._active_base:
            return
        self._active_base = base
        self._selected_session = None
        self._rebuild_active_entries(reset_view=reset_view)

    @staticmethod
    def _default_base(counts: dict[str, int]) -> str:
        """Base par défaut : « Sans » dès qu'il existe, sinon « Avec ».

        Un dossier mixte s'ouvre donc toujours sur la base sans fuseau ; un
        dossier homogène sur son unique type de fuseau.
        """
        if counts.get(AWARE_BASE, 0) > 0 and counts.get(NAIVE_BASE, 0) == 0:
            return AWARE_BASE
        return NAIVE_BASE

    def _refresh_base_controls(self) -> None:
        naive_total = self._base_counts.get(NAIVE_BASE, 0)
        aware_total = self._base_counts.get(AWARE_BASE, 0)
        mixed = naive_total > 0 and aware_total > 0
        if mixed:
            options = (
                (NAIVE_BASE, f"Fuseau : Sans ({naive_total})"),
                (AWARE_BASE, f"Fuseau : Avec ({aware_total})"),
            )
        elif aware_total > 0 and naive_total == 0:
            options = ((AWARE_BASE, f"Fuseau : Avec ({aware_total})"),)
        else:
            options = ((NAIVE_BASE, f"Fuseau : Sans ({naive_total})"),)
        existing = tuple(
            self.base_mode.itemData(i) for i in range(self.base_mode.count())
        )
        desired = tuple(base for base, _label in options)
        self.base_mode.blockSignals(True)
        try:
            if existing != desired:
                self.base_mode.clear()
                for base, label in options:
                    self.base_mode.addItem(label, base)
            else:
                for i, (_base, label) in enumerate(options):
                    if self.base_mode.itemText(i) != label:
                        self.base_mode.setItemText(i, label)
            index = self.base_mode.findData(self._active_base)
            self.base_mode.setCurrentIndex(index if index >= 0 else 0)
        finally:
            self.base_mode.blockSignals(False)
        self.base_bar.setVisible(mixed)

    def _refresh_session_controls(self) -> None:
        options: list[tuple[str, int]] = [("Session : Toutes", -1)]
        for number, (first, last) in enumerate(self._session_choices):
            count = last - first + 1
            options.append((f"Session : {number + 1}  ({count})", number))
        existing = tuple(
            self.session_mode.itemData(i) for i in range(self.session_mode.count())
        )
        desired = tuple(data for _label, data in options)
        self.session_mode.blockSignals(True)
        try:
            if existing != desired:
                self.session_mode.clear()
                for label, data in options:
                    self.session_mode.addItem(label, data)
            else:
                for i, (label, _data) in enumerate(options):
                    if self.session_mode.itemText(i) != label:
                        self.session_mode.setItemText(i, label)
            target = -1 if self._selected_session is None else self._selected_session
            index = self.session_mode.findData(target)
            self.session_mode.setCurrentIndex(index if index >= 0 else 0)
        finally:
            self.session_mode.blockSignals(False)

    def _on_model_reset(self, *_args) -> None:
        previous_paths = set(self._by_path)
        self._rebuild(reset_session_gap_from=previous_paths)
        current_paths = set(self._by_path)
        if not current_paths or current_paths.isdisjoint(previous_paths):
            self.reset_view()

    def _on_data_changed(self, top_left, bottom_right, _roles=()) -> None:
        proxy = self._proxy
        if proxy is None or proxy.rowCount() != len(self._by_path):
            self._rebuild()
            return
        model = proxy.sourceModel()
        if model is None:
            self._rebuild()
            return
        if not top_left.isValid() or not bottom_right.isValid():
            start_row, end_row = 0, proxy.rowCount() - 1
        else:
            start_row = max(0, top_left.row())
            end_row = min(proxy.rowCount() - 1, bottom_right.row())
        for row in range(start_row, end_row + 1):
            source = proxy.mapToSource(proxy.index(row, 0))
            if not source.isValid():
                self._rebuild()
                return
            record = model.record(source.row())
            if record is None or record.relative_path not in self._by_path:
                self._rebuild()
                return
            entry = self._by_path[record.relative_path]
            timed = _photo_time(record)
            new_t = timed[1] if timed is not None else None
            new_base = timed[0] if timed is not None else None
            if (
                new_t != entry["t"]
                or new_base != entry["base"]
                or (record.camera_label or "—") != (entry["record"].camera_label or "—")
                or _focal_key(record) != _focal_key(entry["record"])
            ):
                self._rebuild()
                return
            entry["record"] = record
            entry["status"] = model.status_code(record.relative_path)
            entry["severity"] = _entry_severity(model, record.relative_path)
        self._sync_selection()
        self._refresh_text()
        self._canvas.update()

    def _rebuild(self, *_args, reset_session_gap_from: set[str] | None = None) -> None:
        self._canvas._hover = -1
        self._canvas._cancel_interaction()
        self._entries = []
        self._undated = []
        self._by_path = {}
        self._all_by_base = {NAIVE_BASE: [], AWARE_BASE: []}
        self._sessions = []
        self._gaps = []
        self._bursts = []
        proxy = self._proxy
        if proxy is not None:
            model = proxy.sourceModel()
            if model is not None:
                for row in range(proxy.rowCount()):
                    source = proxy.mapToSource(proxy.index(row, 0))
                    if not source.isValid():
                        continue
                    record = model.record(source.row())
                    if record is None:
                        continue
                    timed = _photo_time(record)
                    item = {
                        "row": row,
                        "path": record.relative_path,
                        "t": timed[1] if timed is not None else None,
                        "base": timed[0] if timed is not None else None,
                        "record": record,
                        "status": model.status_code(record.relative_path),
                        "severity": _entry_severity(model, record.relative_path),
                        "pos": 0.0,
                    }
                    self._by_path[record.relative_path] = item
                    if timed is None:
                        self._undated.append(item)
                    else:
                        self._all_by_base[timed[0]].append(item)
        source_records = self._all_source_records()
        counts = {NAIVE_BASE: 0, AWARE_BASE: 0}
        for record in source_records:
            timed = _photo_time(record)
            if timed is not None:
                counts[timed[0]] += 1
        self._base_counts = counts
        dataset_changed = False
        if reset_session_gap_from is not None:
            current_paths = set(self._by_path)
            dataset_changed = (
                not current_paths or current_paths.isdisjoint(reset_session_gap_from)
            )
        if dataset_changed or not self._session_defaults:
            self._active_base = self._default_base(counts)
            self._selected_session = None
            self._set_default_session_gap(source_records)
        elif counts[self._active_base] == 0 and (
            counts[NAIVE_BASE] > 0 or counts[AWARE_BASE] > 0
        ):
            self._active_base = self._default_base(counts)
            self._selected_session = None
            self._set_default_session_gap(source_records)
        self._rebuild_active_entries(reset_view=False)

    def _active_known_paths(self) -> set[str]:
        return {e["path"] for e in self._entries} | {
            e["path"] for e in self._undated
        }

    def _rebuild_active_entries(self, *, reset_view: bool) -> None:
        """Reconstruit l'axe de la base active (positions, structure, légende)."""
        self._canvas._hover = -1
        self._canvas._cancel_interaction()
        # Purge d'abord la structure de l'ancien axe : un paint intermédiaire
        # ne doit jamais voir les index de sessions de la base précédente.
        self._sessions = []
        self._gaps = []
        self._bursts = []
        full_entries = sorted(
            self._all_by_base.get(self._active_base, []),
            key=lambda e: (e["t"], e["path"]),
        )
        self._camera_labels = {}
        for entry in full_entries:
            record = entry["record"]
            self._camera_labels.setdefault(
                _camera_key(record), record.camera_label or "—"
            )
        self._camera_keys = sorted(
            Counter(_camera_key(e["record"]) for e in full_entries),
            key=lambda key: self._camera_labels.get(key, key),
        )
        self._focal_keys = sorted(
            Counter(_focal_key(e["record"]) for e in full_entries)
        )
        self._camera_index = {key: index for index, key in enumerate(self._camera_keys)}
        self._focal_index = {key: index for index, key in enumerate(self._focal_keys)}
        for entry in full_entries:
            entry["cam_bucket"] = self._camera_index[_camera_key(entry["record"])]
            entry["focal_bucket"] = self._focal_index[_focal_key(entry["record"])]
        self._sync_session_spin()
        self._entries = full_entries
        self._compute_structure()
        full_sessions = list(self._sessions)
        full_gaps = list(self._gaps)
        full_bursts = list(self._bursts)
        self._session_choices = full_sessions
        self._session_by_path = {}
        for number, (first, last) in enumerate(full_sessions):
            for entry in full_entries[first:last + 1]:
                self._session_by_path[entry["path"]] = number
        if self._selected_session is not None and not (
            0 <= self._selected_session < len(full_sessions)
        ):
            self._selected_session = None
        if self._selected_session is None:
            self._session_numbers = list(range(1, len(full_sessions) + 1))
        else:
            selected = self._selected_session
            first, last = full_sessions[selected]
            self._entries = full_entries[first:last + 1]
            self._sessions = [(0, len(self._entries) - 1)] if self._entries else []
            self._gaps = [
                (index - first, delta)
                for index, delta in full_gaps
                if first <= index < last
            ]
            self._bursts = [
                (start - first, end - first)
                for start, end in full_bursts
                if first <= start and end <= last
            ]
            self._session_numbers = [selected + 1]
        self._camera_counts = Counter(
            _camera_key(e["record"]) for e in self._entries
        )
        self._focal_counts = Counter(_focal_key(e["record"]) for e in self._entries)
        self._compute_positions()
        if reset_view:
            self.reset_view()
        else:
            self._recenter_if_no_entry_in_view()
        if self._shared_selection and self._last_external_selection is not None:
            self._apply_external_selection()
        else:
            self._sync_selection(self._active_known_paths())
        self._refresh_text()
        self._refresh_base_controls()
        self._refresh_session_controls()
        self._canvas.update()

    def _recenter_if_no_entry_in_view(self) -> None:
        """Recentre si aucune entrée datée ne tombe dans [view0, view1]."""
        if not self._entries:
            return
        if any(
            self._view0 - 1e-9 <= entry["pos"] <= self._view1 + 1e-9
            for entry in self._entries
        ):
            return
        self.reset_view()

    def _compute_positions(self) -> None:
        count = len(self._entries)
        if count == 0:
            return
        if count == 1:
            self._entries[0]["pos"] = 0.5
            return
        mode = self.scale_mode.currentData()
        deltas = [
            max(0.0, self._entries[i + 1]["t"] - self._entries[i]["t"])
            for i in range(count - 1)
        ]
        weights = (
            [d ** _COMPRESSED_EXPONENT for d in deltas]
            if mode == "compressed"
            else deltas
        )
        total = sum(weights)
        if total <= 0:
            # Cas dégénéré (toutes les dates identiques, Δt = 0 possible) :
            # répartition régulière pour que les marques restent séparées.
            # Ce n'est pas une échelle séquentielle offerte à l'utilisateur.
            for index, entry in enumerate(self._entries):
                entry["pos"] = index / (count - 1)
            return
        running = 0.0
        self._entries[0]["pos"] = 0.0
        for index, weight in enumerate(weights):
            running += weight
            self._entries[index + 1]["pos"] = min(1.0, running / total)

    def _compute_structure(self) -> None:
        """Détecte sessions, trous et rafales (au moins 3 photos par rafale).

        Un trou est plafonné à la durée de session (au-delà : nouvelle
        session) ; son seuil, facteur × médiane, a un plancher de 0,5 s.
        """
        entries = self._entries
        if len(entries) < 2:
            if entries:
                self._sessions = [(0, 0)]
            return
        deltas = [
            max(0.0, entries[i + 1]["t"] - entries[i]["t"])
            for i in range(len(entries) - 1)
        ]
        session_seconds = float(self.session_spin.value()) * 60.0
        start = 0
        for index, delta in enumerate(deltas):
            if delta > session_seconds:
                self._sessions.append((start, index))
                start = index + 1
        self._sessions.append((start, len(entries) - 1))
        positive = sorted(d for d in deltas if d > 0)
        median = positive[len(positive) // 2] if positive else 0.0
        threshold = max(_MIN_GAP_THRESHOLD_S, median * float(self.gap_spin.value()))
        for index, delta in enumerate(deltas):
            if threshold < delta <= session_seconds:
                self._gaps.append((index, delta))
        burst_seconds = float(self.burst_spin.value())
        run_start = None
        for index, delta in enumerate(deltas):
            if delta <= burst_seconds:
                if run_start is None:
                    run_start = index
            else:
                if run_start is not None and index - run_start + 1 >= 3:
                    self._bursts.append((run_start, index))
                run_start = None
        if run_start is not None and len(entries) - run_start >= 3:
            self._bursts.append((run_start, len(entries) - 1))

    def _bucket(self, entry) -> int:
        mode = self.color_mode.currentData()
        if mode == "camera":
            if "cam_bucket" in entry:
                return entry["cam_bucket"]
            key = _camera_key(entry["record"])
            if key in self._camera_index:
                return self._camera_index[key]
            return self._camera_keys.index(key) if key in self._camera_keys else 0
        if mode == "focal":
            if "focal_bucket" in entry:
                return entry["focal_bucket"]
            key = _focal_key(entry["record"])
            if key in self._focal_index:
                return self._focal_index[key]
            return self._focal_keys.index(key) if key in self._focal_keys else 0
        return 0

    def color_of(self, entry) -> str:
        mode = self.color_mode.currentData()
        if mode == "status":
            return _TIMELINE_STATUS_COLORS.get(STATUS_GROUP_OF_CODE.get(entry["status"], ""), "#6b7280")
        if mode == "severity":
            return SEVERITY_COLORS.get(entry["severity"], "#9aa3b2")
        if mode == "gps":
            return "#4cc9f0" if entry["record"].has_gps else "#6b7280"
        return _TIMELINE_PALETTE[self._bucket(entry) % len(_TIMELINE_PALETTE)]

    def draw_shape(self, painter: QPainter, x: float, y: float, entry, color: QColor, selected: bool) -> None:
        mode = self.color_mode.currentData()
        if mode in ("camera", "focal"):
            shape = _TIMELINE_SHAPES[self._bucket(entry) % len(_TIMELINE_SHAPES)]
        else:
            shape = "dot"
        size = 4.5 if selected else 3.2
        painter.setPen(QPen(QColor("#ffffff") if selected else color.darker(120), 1))
        painter.setBrush(color)
        if shape == "square":
            painter.drawRect(QRectF(x - size, y - size, size * 2, size * 2))
        elif shape == "triangle":
            path = QPainterPath()
            path.moveTo(x, y - size)
            path.lineTo(x + size, y + size)
            path.lineTo(x - size, y + size)
            path.closeSubpath()
            painter.drawPath(path)
        elif shape == "diamond":
            path = QPainterPath()
            path.moveTo(x, y - size)
            path.lineTo(x + size, y)
            path.lineTo(x, y + size)
            path.lineTo(x - size, y)
            path.closeSubpath()
            painter.drawPath(path)
        elif shape == "bar":
            painter.drawRect(QRectF(x - size, y - size / 2, size * 2, size))
        elif shape == "cross":
            painter.drawLine(QPointF(x - size, y), QPointF(x + size, y))
            painter.drawLine(QPointF(x, y - size), QPointF(x, y + size))
        elif shape == "chevron":
            painter.drawLine(QPointF(x - size, y + size), QPointF(x, y - size))
            painter.drawLine(QPointF(x, y - size), QPointF(x + size, y + size))
        elif shape == "circle":
            painter.drawEllipse(QPointF(x, y), size, size)
        else:
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(QPointF(x, y), size * 0.8, size * 0.8)

    def tooltip_of(self, entry) -> str:
        record = entry["record"]
        moment = _entry_moment_text(entry)
        focal = record.focal_length_mm
        lines = [entry["path"], moment]
        lines.append("Appareil : " + (record.camera_label or "—"))
        lines.append("Focale : " + (f"{fr_number(focal, 1)} mm" if focal else "—"))
        lines.append("Statut : " + display_status_label(entry["status"]))
        return html.escape("\n".join(lines), quote=False)

    def _mixed_view_html(self) -> str:
        if not self._mixed_mode_active():
            return ""
        if self._is_aware_view():
            label = "Vue : <b>Avec fuseau</b> (UTC)"
        else:
            label = "Vue : <b>Sans fuseau</b> (heure du boîtier)"
        off_note = self._off_axis_note()
        suffix = f" · <b>{off_note}</b>" if off_note else ""
        return f"<span style='color:#f59e0b'>{label}{suffix}</span>"

    def _mixed_view_text(self) -> str:
        if not self._mixed_mode_active():
            return ""
        if self._is_aware_view():
            text = "Vue : Avec fuseau (UTC)."
        else:
            text = "Vue : Sans fuseau (heure du boîtier)."
        off_note = self._off_axis_note()
        if off_note:
            text += f" {off_note}."
        return text

    def _refresh_text(self) -> None:
        entries = self._entries
        visible_count = (
            sum(1 for e in entries if e["status"] != "rejected")
            if self._hide_rejected
            else len(entries)
        )
        if not entries:
            text = "Aucune photographie datée dans la vue courante."
            hint = self._mixed_view_text()
            if hint:
                text = f"{text} {hint}"
            self.stats_label.setText(text)
            self.legend_label.setText("")
            self._refresh_dataset_label()
            return
        rejected = sum(1 for e in entries if e["status"] == "rejected")
        parts = [f"<b>{visible_count}</b> photo(s) affichée(s)"]
        if self._selected_session is not None:
            parts.append(f"<b>Session {self._selected_session + 1}</b>")
        else:
            parts.append(f"<b>{len(self._sessions)}</b> session(s)")
        parts.append(f"<span style='color:#fca5a5'><b>{len(self._gaps)}</b> trou(s)</span>")
        parts.append(f"<span style='color:#fbbf24'><b>{len(self._bursts)}</b> rafale(s)</span>")
        parts.append(f"<span style='color:#fca5a5'><b>{rejected}</b> rejetée(s)</span>")
        if self._undated:
            parts.append(f"<span style='color:#f59e0b'><b>{len(self._undated)}</b> sans date</span>")
        if self._mixed_mode_active():
            parts.append(self._mixed_view_html())
        parts.append(
            _fmt_time_span(entries[0]["t"], entries[-1]["t"], aware=self._is_aware_view())
        )
        self.stats_label.setText(" · ".join(parts))
        mode = self.color_mode.currentData()
        chips = []
        if mode == "status":
            for key, label in STATUS_GROUP_LABELS.items():
                chips.append((label, _TIMELINE_STATUS_COLORS[key]))
        elif mode == "severity":
            for code in SEVERITY_ORDER:
                chips.append((
                    SEVERITY_LABELS.get(code, code),
                    SEVERITY_COLORS.get(code, "#9aa3b2"),
                ))
        elif mode == "gps":
            chips = [("GPS présent", "#4cc9f0"), ("Sans GPS", "#6b7280")]
        elif mode == "camera":
            for index, key in enumerate(self._camera_keys):
                count = self._camera_counts.get(key, 0)
                if count == 0:
                    continue
                name = self._camera_labels.get(key, key)
                chips.append((
                    f"{name} ({count})",
                    _TIMELINE_PALETTE[index % len(_TIMELINE_PALETTE)],
                ))
        elif mode == "focal":
            for index, value in enumerate(self._focal_keys):
                count = self._focal_counts.get(value, 0)
                if count == 0:
                    continue
                label = f"{fr_number(value, 1)} mm ({count})" if value else f"inconnue ({count})"
                chips.append((
                    label,
                    _TIMELINE_PALETTE[index % len(_TIMELINE_PALETTE)],
                ))
        self.legend_label.setText(
            " &nbsp; ".join(
                f"<span style='color:{html.escape(str(color), quote=True)}'>■</span> "
                f"{html.escape(str(name))}"
                for name, color in chips
            )
        )
        self._refresh_dataset_label()

    def _set_span(self, fraction: float, anchor: float) -> None:
        fraction = max(0.02, min(1.0, fraction))
        anchor = max(0.0, min(1.0, anchor))
        ratio = (anchor - self._view0) / max(1e-9, self._view1 - self._view0)
        start = anchor - ratio * fraction
        end = start + fraction
        if start < 0.0:
            start, end = 0.0, fraction
        if end > 1.0:
            end, start = 1.0, max(0.0, 1.0 - fraction)
        self._view0, self._view1 = start, end
        self.zoom_slider.blockSignals(True)
        self.zoom_slider.setValue(int(round(fraction * 100)))
        self.zoom_slider.blockSignals(False)
        self._sync_position_slider()
        self._canvas.update()

    def zoom(self, factor: float, anchor: float) -> None:
        self._set_span((self._view1 - self._view0) * factor, anchor)

    def pan(self, delta: float) -> None:
        span = self._view1 - self._view0
        start = max(0.0, min(1.0 - span, self._view0 + delta))
        self._view0, self._view1 = start, start + span
        self._sync_position_slider()
        self._canvas.update()

    def reset_view(self) -> None:
        self._set_span(1.0, 0.5)

    def set_shared_selection(self, enabled: bool) -> None:
        """Active le mode sélection partagée (purges de visibilité silencieuses)."""
        self._shared_selection = bool(enabled)

    def set_selected_paths(self, paths: Iterable[str]) -> None:
        """Applique une sélection externe silencieuse (sous-ensemble affichable).

        Seules les photographies datées de la base affichée, présentes dans le
        proxy courant et non masquées par « Masquer rejetées » sont retenues ;
        aucun signal n'est émis. La sélection externe est mémorisée pour être
        réappliquée lors d'un changement de base.
        """
        self._last_external_selection = tuple(paths)
        self._apply_external_selection()

    def _apply_external_selection(self) -> None:
        available = {e["path"] for e in self._entries}
        if self._hide_rejected:
            available = {
                path
                for path in available
                if self._by_path.get(path, {}).get("status") != "rejected"
            }
        selection = {
            path for path in (self._last_external_selection or ()) if path in available
        }
        if selection != self._selection:
            self._selection = selection
            self._canvas.update()

    def selected_paths(self) -> list[str]:
        if not self._selection:
            return []
        paths = [e["path"] for e in self._entries if e["path"] in self._selection]
        paths.extend(e["path"] for e in self._undated if e["path"] in self._selection)
        return paths

    def select_path(self, path: str) -> bool:
        """Sélectionne et centre une photographie datée sur la frise.

        Bascule sur la base temporelle de la photographie si nécessaire et, si
        une session unique est affichée, sur la session contenant la photo (le
        zoom est alors réinitialisé). Révèle automatiquement la photo si
        « Masquer rejetées » la masque. Retourne False si le chemin est inconnu
        ou sans date.
        """
        entry = self._by_path.get(path)
        if entry is None or entry.get("t") is None:
            return False
        base = entry.get("base")
        if base != self._active_base:
            self._active_base = base
            self._selected_session = None
            self._rebuild_active_entries(reset_view=True)
            entry = self._by_path.get(path)
            if entry is None or entry.get("t") is None:
                return False
        target_session = self._session_by_path.get(path)
        if (
            self._selected_session is not None
            and target_session is not None
            and target_session != self._selected_session
        ):
            self._selected_session = target_session
            self._rebuild_active_entries(reset_view=True)
            entry = self._by_path.get(path)
            if entry is None or entry.get("t") is None:
                return False
        if self._hide_rejected and entry.get("status") == "rejected":
            self.hide_rejected_check.setChecked(False)
        self._selection = {path}
        current_center = (self._view0 + self._view1) / 2.0
        self.pan(entry["pos"] - current_center)
        self.photoSelected.emit(path)
        self.selectionChanged.emit(self.selected_paths())
        return True

    def _sync_selection(self, known: set[str] | None = None) -> None:
        previous = set(self._selection)
        if known is not None:
            self._selection &= known
        if self._hide_rejected:
            self._selection = {
                path for path in self._selection
                if self._by_path.get(path, {}).get("status") != "rejected"
            }
        if self._selection != previous and not self._shared_selection:
            self.selectionChanged.emit(self.selected_paths())

    def select_entry(self, index: int, additive: bool) -> None:
        """Sélectionne ou désélectionne la marque d'index donné.

        Clic simple : une photographie non sélectionnée, ou l'une des
        photographies d'une sélection multiple, devient l'unique photographie
        sélectionnée ; cliquer sur l'unique photographie déjà sélectionnée la
        désélectionne. ``additive`` (Ctrl+clic) ajoute ou retire la
        photographie sans modifier les autres.

        L'index vient du canvas, recalculé à chaque _rebuild : un index
        périmé (entrées retirées entre-temps) est ignoré sans lever
        IndexError.
        """
        if not 0 <= index < len(self._entries):
            return
        entry = self._entries[index]
        if self._hide_rejected and entry["status"] == "rejected":
            return
        path = entry["path"]
        if additive:
            if path in self._selection:
                self._selection.discard(path)
            else:
                self._selection.add(path)
        elif self._selection == {path}:
            self._selection.clear()
        else:
            self._selection = {path}
        self._canvas.update()
        self.photoSelected.emit(path)
        self.selectionChanged.emit(self.selected_paths())

    def select_range(self, x0: float, x1: float, additive: bool) -> None:
        if not additive:
            self._selection = set()
        entries = self._entries
        if entries and self._canvas._plot.width() > 0:
            p0 = self._canvas._pos_of(min(x0, x1)) - 1e-9
            p1 = self._canvas._pos_of(max(x0, x1)) + 1e-9
            lo = bisect_left(entries, p0, key=lambda e: e["pos"])
            hi = bisect_right(entries, p1, key=lambda e: e["pos"])
            subset = entries[lo:hi]
        else:
            subset = entries
        for entry in subset:
            if self._hide_rejected and entry["status"] == "rejected":
                continue
            px = self._canvas._x_of(entry["pos"])
            if x0 <= px <= x1:
                self._selection.add(entry["path"])
        self._canvas.update()
        self.selectionChanged.emit(self.selected_paths())

    def clear_selection(self) -> None:
        self._selection = set()
        self._last_external_selection = None
        self._canvas.update()

    def show_context_menu(self, index: int, global_position) -> None:
        if 0 <= index < len(self._entries):
            entry = self._entries[index]
            if not (self._hide_rejected and entry["status"] == "rejected"):
                if entry["path"] not in self._selection:
                    self._selection = {entry["path"]}
                    self._canvas.update()
                    self.photoSelected.emit(entry["path"])
                    self.selectionChanged.emit(self.selected_paths())
        paths = self.selected_paths()
        statuses = [
            self._by_path[path].get("status") for path in paths if path in self._by_path
        ]
        has_rejected = any(status == "rejected" for status in statuses)
        has_not_rejected = any(status != "rejected" for status in statuses)
        suffix = f" ({len(paths)})"
        menu = QMenu(self)
        try:
            menu.setStyleSheet(CONTEXT_MENU_QSS)
            reject_action = None
            keep_action = None
            lock_reason = model_lock_reason(self._proxy)
            if has_not_rejected:
                if lock_reason is not None and lock_reason != LOCK_REASON_DUPLICATES:
                    reject_action = menu.addAction(lock_reason_menu_label(lock_reason))
                    reject_action.setEnabled(False)
                    reject_action.setToolTip(lock_reason_tooltip(lock_reason))
                else:
                    reject_action = menu.addAction(f"Rejeter la sélection{suffix}")
                    reject_action.setEnabled(lock_reason is None)
                    if lock_reason is not None:
                        reject_action.setToolTip(lock_reason_tooltip(lock_reason))
            if has_rejected:
                keep_action = menu.addAction(f"Conserver la sélection{suffix}")
                if lock_reason is not None and lock_reason != LOCK_REASON_DUPLICATES:
                    keep_action.setEnabled(False)
                    keep_action.setToolTip(lock_reason_tooltip(lock_reason))
            if reject_action is not None or keep_action is not None:
                menu.addSeparator()
            table_action = None
            gallery_action = None
            gps_action = None
            if len(paths) == 1:
                table_action = menu.addAction("Afficher dans le tableau")
                gallery_action = menu.addAction("Afficher dans la galerie")
                gps_action = menu.addAction("Localiser dans la carte GPS")
                record = self._by_path[paths[0]].get("record")
                gps = getattr(record, "gps", None)
                if not (
                    getattr(record, "has_gps", False)
                    and gps is not None
                    and is_valid_lat_lon(gps.latitude, gps.longitude)
                ):
                    gps_action.setEnabled(False)
                    gps_action.setToolTip(
                        "Photographie sans coordonnées GPS exploitables : "
                        "absente de la carte GPS"
                    )
            zoom_action = menu.addAction("Recentrer la frise")
            chosen = menu.exec(global_position)
            valid_paths = [p for p in paths if p in self._by_path]
            if reject_action is not None and chosen is reject_action and valid_paths:
                self.rejectionRequested.emit(valid_paths, True)
            elif keep_action is not None and chosen is keep_action and valid_paths:
                self.rejectionRequested.emit(valid_paths, False)
            elif table_action is not None and chosen is table_action and valid_paths:
                self.showInTableRequested.emit(valid_paths[0])
            elif gallery_action is not None and chosen is gallery_action and valid_paths:
                self.showInGalleryRequested.emit(valid_paths[0])
            elif gps_action is not None and chosen is gps_action and valid_paths:
                self.showInGpsMapRequested.emit(valid_paths[0])
            elif chosen is zoom_action:
                self.reset_view()
        finally:
            menu.deleteLater()

    def _default_export_path(self) -> str:
        candidates = (
            self._last_export_dir,
            QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation),
            QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation),
            QDir.homePath(),
            str(Path.home()),
        )
        for folder in candidates:
            if folder and Path(folder).is_dir():
                return str(Path(folder) / "frise_temporelle.png")
        return "frise_temporelle.png"

    def export_png(self) -> None:
        self._refresh_dataset_label()
        target, _ = QFileDialog.getSaveFileName(
            self,
            "Exporter la frise temporelle",
            self._default_export_path(),
            "Image PNG (*.png)",
        )
        if not target:
            return
        target_path = Path(target)
        if target_path.suffix.lower() != ".png":
            name = target_path.name.rstrip(".")
            if not name:
                QMessageBox.warning(self, "Export impossible", "Nom de fichier invalide.")
                return
            target_path = target_path.with_name(f"{name}.png")
        target = str(target_path)

        pad = 12
        gap = 8
        root_layout = self.layout()
        if root_layout is not None:
            root_layout.activate()
        canvas_size = self._canvas.size()
        if not canvas_size.isValid() or canvas_size.width() <= 0 or canvas_size.height() <= 0:
            hint = self._canvas.sizeHint()
            canvas_size = QSize(max(640, hint.width()), max(280, hint.height()))
            self._canvas.resize(canvas_size)
        footer_layout = self._footer_panel.layout()
        if footer_layout is not None:
            footer_layout.activate()
        if (
            self._footer_panel.isVisible()
            and self._footer_panel.width() == canvas_size.width()
            and self._footer_panel.height() > 0
        ):
            footer_size = self._footer_panel.size()
        else:
            w = canvas_size.width()
            h = (
                self._footer_panel.heightForWidth(w)
                if self._footer_panel.hasHeightForWidth()
                else self._footer_panel.sizeHint().height()
            )
            if h <= 0:
                h = self._footer_panel.sizeHint().height()
            footer_size = QSize(w, max(1, h))
            self._footer_panel.resize(footer_size)
            if footer_layout is not None:
                footer_layout.activate()

        total_size = QSize(
            canvas_size.width() + 2 * pad,
            canvas_size.height() + gap + footer_size.height() + 2 * pad,
        )
        scale = 2
        image = QImage(
            QSize(total_size.width() * scale, total_size.height() * scale),
            QImage.Format.Format_ARGB32_Premultiplied,
        )
        if image.isNull():
            QMessageBox.warning(
                self,
                "Export impossible",
                "Mémoire insuffisante pour générer l'image.",
            )
            return
        image.setDevicePixelRatio(float(scale))
        image.fill(QColor("#12141a"))

        with _painter_scope(image) as painter:
            if painter.isActive():
                painter.translate(pad, pad)
                self._canvas.render(painter, QPoint(0, 0))

        with _painter_scope(image) as painter:
            if painter.isActive():
                painter.translate(pad, pad + canvas_size.height() + gap)
                self._footer_panel.render(
                    painter, QPoint(0, 0), QRegion(), QWidget.RenderFlag.DrawChildren
                )

        if self.isVisible() and root_layout is not None:
            root_layout.activate()

        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass  # L'écriture juste après signalera l'erreur éventuelle.

        writer = QImageWriter(target, QByteArray(b"PNG"))
        if writer.write(image):
            self._last_export_dir = str(target_path.parent)
            QMessageBox.information(
                self,
                "Frise exportée",
                "La frise temporelle a été exportée vers :\n" + target,
            )
        else:
            detail = writer.errorString()
            message = "L'image n'a pas pu être écrite à cet emplacement."
            if detail:
                message += f"\n\nDétail : {detail}"
            QMessageBox.warning(self, "Export impossible", message)