"""Tests unitaires, d'intégration et offscreen de ``gui/timeline_view.py``."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, ClassVar, cast

import pytest
from PySide6.QtCore import (
    QAbstractTableModel,
    QCoreApplication,
    QEvent,
    QModelIndex,
    QPersistentModelIndex,
    QPoint,
    QPointF,
    QSortFilterProxyModel,
    Qt,
)
from PySide6.QtGui import (
    QFocusEvent,
    QFontMetrics,
    QImage,
    QImageWriter,
    QMouseEvent,
    QWheelEvent,
)
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu, QVBoxLayout, QWidget

import gui.timeline_view as tv_mod
from core.models import GpsState, PhotoStatus
from core.time_range import AWARE_BASE, NAIVE_BASE, temporal_axis_seconds
from gui.results_view import PhotoFilterProxy, PhotoTableModel
from gui.timeline_view import (
    PhotoTimelineView,
    _entry_moment_text,
    _entry_severity,
    _fmt_axis,
    _fmt_span,
    _fmt_tick,
    _fmt_time_span,
    _focal_key,
    _painter_scope,
    _photo_time,
    _session_band_label,
)
from gui.ui_helpers import (
    _COMBO_POPUP_MARGIN,
    _COMBO_POPUP_MAX_WIDTH,
    _CompactPopupComboBox,
)
from tests.factories import make_dated_photos, make_gps, make_photo, make_report

# ---------------------------------------------------------------------------
# Doubles Qt minimaux pour les tests unitaires isolés
# ---------------------------------------------------------------------------


class _FakeTableModel(QAbstractTableModel):
    """Modèle minimal exposant le repli ``_severity_by_photo``."""

    def __init__(
        self,
        photos: tuple[Any, ...] = (),
        statuses: dict[str, str] | None = None,
        severities: dict[str, str] | None = None,
    ) -> None:
        super().__init__()
        self._photos = list(photos)
        self._statuses = dict(statuses or {})
        self._severity_by_photo = dict(severities or {})

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else len(self._photos)

    def columnCount(self, parent: QModelIndex | QPersistentModelIndex | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else 1

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._photos)):
            return None
        if role == Qt.DisplayRole:
            return self._photos[index.row()].relative_path
        return None

    def record(self, row: int) -> Any:
        return self._photos[row] if 0 <= row < len(self._photos) else None

    def status_code(self, relative_path: str) -> str:
        return self._statuses.get(relative_path, "to_review")

    def set_status_codes(self, updates: dict[str, str]) -> None:
        self._statuses.update(updates)
        if self._photos:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self._photos) - 1, 0))

    def replace_photos(self, photos: tuple[Any, ...]) -> None:
        self.beginResetModel()
        self._photos = list(photos)
        self.endResetModel()


class _PublicTableModel(_FakeTableModel):
    """Variante exposant l'API publique ``findings_for_path`` / ``severity_for_path``."""

    def __init__(
        self,
        photos: tuple[Any, ...] = (),
        statuses: dict[str, str] | None = None,
        findings: dict[str, tuple[Any, ...]] | None = None,
        severities: dict[str, str] | None = None,
    ) -> None:
        super().__init__(photos, statuses, severities)
        self._findings = dict(findings or {})

    def findings_for_path(self, relative_path: str) -> tuple[Any, ...]:
        return self._findings.get(relative_path, ())

    def severity_for_path(self, relative_path: str) -> str:
        return self._severity_by_photo.get(relative_path, "")


class _FakeFilterProxy(QSortFilterProxyModel):
    def __init__(
        self,
        source_model: _FakeTableModel | None = None,
        *,
        rejections_locked: bool = False,
    ) -> None:
        super().__init__()
        self.rejections_locked = rejections_locked
        self.hidden_paths: set[str] = set()
        if source_model is not None:
            self.setSourceModel(source_model)

    def filterAcceptsRow(self, source_row: int, _source_parent: QModelIndex) -> bool:
        model = self.sourceModel()
        if model is None:
            return False
        record = cast(_FakeTableModel, model).record(source_row)
        return record is not None and record.relative_path not in self.hidden_paths


@pytest.fixture
def make_timeline(qt_app):
    """Fabrique de ``PhotoTimelineView`` avec nettoyage Qt garanti en fin de test."""
    created: list[QWidget] = []

    def _create(
        proxy: QSortFilterProxyModel | None = None,
        *,
        parent: QWidget | None = None,
        show: bool = False,
        size: tuple[int, int] = (920, 420),
    ) -> PhotoTimelineView:
        view = PhotoTimelineView(parent)
        created.append(view if parent is None else parent)
        if proxy is not None:
            view.set_model(proxy)
        if show:
            target = view if parent is None else parent
            target.resize(*size)
            target.show()
            qt_app.processEvents()
            view._canvas.grab()
        return view

    yield _create

    for widget in reversed(created):
        try:
            widget.close()
        finally:
            widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qt_app.processEvents()


@pytest.fixture
def fake_menu(monkeypatch: pytest.MonkeyPatch):
    """Menu sans ``exec()`` modal pour tester les actions du menu contextuel."""

    class FakeMenu(QMenu):
        instances: ClassVar[list[FakeMenu]] = []
        return_text: str | None = None

        def __init__(self, parent: QWidget | None = None) -> None:
            super().__init__(parent)
            type(self).instances.append(self)

        def exec(self, *_args, **_kwargs):
            self.states = {
                action.text(): action.isEnabled()
                for action in self.actions()
                if action.text()
            }
            if type(self).return_text is None:
                return None
            for action in self.actions():
                if action.text() == type(self).return_text:
                    return action
            return None

    monkeypatch.setattr(tv_mod, "QMenu", FakeMenu)
    return FakeMenu


def _entry_click_point(view: PhotoTimelineView, index: int) -> QPoint:
    canvas = view._canvas
    x = round(canvas._x_of(view._entries[index]["pos"]))
    y = round((canvas._plot.top() + canvas._baseline) / 2)
    return QPoint(x, y)


def _send_mouse_move(
    widget: QWidget,
    pos: QPoint,
    *,
    buttons: Qt.MouseButton = Qt.NoButton,
    modifiers: Qt.KeyboardModifier = Qt.NoModifier,
) -> None:
    event = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(pos),
        QPointF(pos),
        QPointF(widget.mapToGlobal(pos)),
        Qt.NoButton,
        buttons,
        modifiers,
    )
    QApplication.sendEvent(widget, event)


# ---------------------------------------------------------------------------
# Helpers purs
# ---------------------------------------------------------------------------


class TestTimelineHelpers:
    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [
            (0, "0 s"),
            (12.34, "12 s"),
            (89.99, "89 s"),
            (90, "2 min"),
            (3590, "1 h"),
            (3599, "1 h"),
            (3600, "1 h"),
            (3661, "1 h 01"),
            (172799, "48 h"),
            (172800, "48 h"),
            (-5, "0 s"),
            (float("nan"), "—"),
            (float("inf"), "—"),
            ("abc", "—"),
        ],
    )
    def test_fmt_span(self, seconds: Any, expected: str) -> None:
        assert _fmt_span(seconds) == expected

    def test_session_band_label_includes_total_sessions(self) -> None:
        assert _session_band_label(1, 78, 5) == (
            "Session 1  ·  78 photos  ·  Total 5 sessions"
        )
        assert _session_band_label(2, 1, 2) == (
            "Session 2  ·  1 photo  ·  Total 2 sessions"
        )
        assert _session_band_label(1, 1, 1) == (
            "Session 1  ·  1 photo  ·  Total 1 session"
        )

    @pytest.mark.parametrize(
        ("start", "end", "aware", "expected"),
        [
            (
                datetime(2018, 7, 1, 17, 41),
                datetime(2018, 7, 1, 17, 41),
                False,
                "01/07/2018 17:41",
            ),
            (
                datetime(2026, 5, 16, 11, 41, 12, 200000),
                datetime(2026, 5, 16, 11, 41, 12, 700000),
                False,
                "16/05/2026 11:41",
            ),
            (
                datetime(2026, 5, 16, 11, 41, 12),
                datetime(2026, 5, 16, 11, 41, 48),
                False,
                "16/05/2026 11:41:12 → 11:41:48 (36 s)",
            ),
            (
                datetime(2026, 5, 16, 11, 41),
                datetime(2026, 5, 16, 14, 26),
                False,
                "16/05/2026 11:41 → 14:26 (2 h 45)",
            ),
            (
                datetime(2026, 5, 16, 23, 59, 30),
                datetime(2026, 5, 17, 0, 0, 10),
                False,
                "16/05/2026 23:59:30 → 17/05 00:00:10 (40 s)",
            ),
            (
                datetime(2026, 5, 16, 23, 0),
                datetime(2026, 5, 17, 1, 0),
                False,
                "16/05/2026 23:00 → 17/05 01:00 (2 h)",
            ),
            (
                datetime(2026, 5, 16, 10, 0),
                datetime(2026, 5, 18, 10, 0),
                False,
                "16/05/2026 → 18/05/2026 (2 j)",
            ),
            (
                datetime(2026, 1, 1, 10, 0),
                datetime(2026, 3, 31, 10, 0),
                False,
                "01/01/2026 → 31/03/2026",
            ),
            (
                datetime(2026, 6, 1, 8, 0, tzinfo=UTC),
                datetime(2026, 6, 1, 8, 0, tzinfo=UTC),
                True,
                "01/06/2026 08:00 UTC",
            ),
            (
                datetime(2026, 5, 16, 11, 41, 12, tzinfo=UTC),
                datetime(2026, 5, 16, 11, 41, 48, tzinfo=UTC),
                True,
                "16/05/2026 11:41:12 → 11:41:48 UTC (36 s)",
            ),
        ],
    )
    def test_fmt_time_span_aligned_with_time_range_card(
        self, start: datetime, end: datetime, aware: bool, expected: str
    ) -> None:
        # Les coordonnées d'axe sont des secondes epoch (heure murale pour le naïf).
        assert _fmt_time_span(
            temporal_axis_seconds(start), temporal_axis_seconds(end), aware=aware
        ) == expected

    def test_fmt_time_span_protects_invalid_bounds(self) -> None:
        assert _fmt_time_span(float("nan"), 0.0) == "—"
        assert _fmt_time_span(0.0, 10**20, aware=True) == "—"

    def test_fmt_axis_protects_aberrant_dates_and_uses_utc(self) -> None:
        assert _fmt_axis(0, "%Y") == "1970"
        assert _fmt_axis(float("nan"), "%Y") == "—"
        assert _fmt_axis(float("inf"), "%Y") == "—"
        assert _fmt_axis(10**20, "%Y") == "—"

    def test_fmt_tick_scales_and_utc_suffix(self) -> None:
        moment = datetime(2026, 1, 1, 12, 30, 45)
        epoch = temporal_axis_seconds(moment)
        assert _fmt_tick(epoch, 60) == "12:30:45"
        assert _fmt_tick(epoch, 600) == "12:30"
        assert _fmt_tick(epoch, 200_000) == "01/01 12:30"
        assert _fmt_tick(epoch, 5_000_000) == "01/01/26"
        assert _fmt_tick(epoch, 60, aware=True) == "12:30:45 UTC"
        assert _fmt_tick(10**20, 60, aware=True) == "—"

    def test_photo_time_separates_naive_wall_clock_and_aware_utc(self) -> None:
        naive_moment = datetime(2026, 1, 1, 10, 0, 0)
        aware_moment = datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC)
        plus2_moment = datetime(
            2026, 1, 1, 12, 0, 0, tzinfo=timezone(timedelta(hours=2))
        )
        naive_event = _photo_time(make_photo(datetime_original=naive_moment))
        assert naive_event == (NAIVE_BASE, temporal_axis_seconds(naive_moment))
        assert naive_event is not None
        assert naive_event[1] == (naive_moment - datetime(1970, 1, 1)).total_seconds()
        aware_event = _photo_time(make_photo(datetime_original=plus2_moment))
        assert aware_event == (AWARE_BASE, temporal_axis_seconds(aware_moment))
        # SubSecTimeOriginal intégré, fuseau conservé.
        assert _photo_time(
            make_photo(datetime_original=naive_moment, subsec="250000")
        ) == (
            NAIVE_BASE,
            temporal_axis_seconds(naive_moment.replace(microsecond=250000)),
        )
        # Représentations tolérées par héritage.
        assert _photo_time(make_photo(datetime_original=None)) is None
        assert _photo_time(make_photo(datetime_original=True)) is None
        assert _photo_time(make_photo(datetime_original="2026-01-01T10:00:00")) == (
            NAIVE_BASE,
            temporal_axis_seconds(naive_moment),
        )
        assert _photo_time(make_photo(datetime_original="2026-01-01T10:00:00Z")) == (
            AWARE_BASE,
            temporal_axis_seconds(aware_moment),
        )
        assert _photo_time(make_photo(datetime_original="pas une date")) is None
        assert _photo_time(make_photo(datetime_original=12.5)) == (AWARE_BASE, 12.5)
        assert _photo_time(make_photo(datetime_original=10)) == (AWARE_BASE, 10.0)
        assert _photo_time(make_photo(datetime_original=float("nan"))) is None
        assert _photo_time(make_photo(datetime_original=float("inf"))) is None

        class _BadStamp:
            def timestamp(self) -> float:
                raise OverflowError("hors plage")

        class _InfStamp:
            def timestamp(self) -> float:
                return float("inf")

        assert _photo_time(make_photo(datetime_original=_BadStamp())) is None
        assert _photo_time(make_photo(datetime_original=_InfStamp())) is None

    def test_focal_key_and_entry_severity_resolution(self) -> None:
        assert _focal_key(make_photo("a.jpg", focal_length_mm=None)) == 0.0
        assert _focal_key(make_photo("b.jpg", focal_length_mm=True)) == 0.0
        assert _focal_key(make_photo("c.jpg", focal_length_mm="bad")) == 0.0
        assert _focal_key(make_photo("d.jpg", focal_length_mm=-12.0)) == 0.0
        assert _focal_key(make_photo("e.jpg", focal_length_mm=float("nan"))) == 0.0
        assert _focal_key(make_photo("f.jpg", focal_length_mm=35.14)) == 35.1

        public_model = _PublicTableModel(
            findings={"with.jpg": ("f1",), "empty.jpg": ()},
            severities={"with.jpg": "avertissement", "empty.jpg": "attention"},
        )
        assert _entry_severity(public_model, "with.jpg") == "avertissement"
        assert _entry_severity(public_model, "empty.jpg") == ""

        fallback_model = _FakeTableModel(severities={"a.jpg": "attention"})
        assert _entry_severity(fallback_model, "a.jpg") == "attention"
        assert _entry_severity(fallback_model, "missing.jpg") == ""
        assert _entry_severity(object(), "a.jpg") == ""

    def test_painter_scope_closes_active_painter_even_on_error(self, qt_app) -> None:
        del qt_app
        image = QImage(32, 32, QImage.Format.Format_ARGB32)
        with pytest.raises(RuntimeError, match="boom"), _painter_scope(image) as painter:
            assert painter.isActive()
            raise RuntimeError("boom")
        assert not painter.isActive()


# ---------------------------------------------------------------------------
# Modèle, cycle de vie, échelles et structure
# ---------------------------------------------------------------------------


def test_empty_state_model_replacement_and_disconnect(make_timeline) -> None:
    view = make_timeline()
    assert view._entries == []
    assert view._undated == []
    assert not view.position_slider.isEnabled()
    assert view.zoom_slider.value() == 100
    assert view.stats_label.text() == "—"

    p1 = _FakeFilterProxy(_FakeTableModel(make_dated_photos(3)))
    p2 = _FakeFilterProxy(_FakeTableModel(make_dated_photos(2, prefix="new_")))
    view.set_model(p1)
    assert len(view._entries) == 3

    view.set_model(p2)
    assert len(view._entries) == 2

    # L'ancien proxy ne doit plus déclencher de reconstruction.
    cast(_FakeTableModel, p1.sourceModel()).replace_photos(make_dated_photos(5))
    assert len(view._entries) == 2

    view.set_model(None)
    assert view._entries == []
    assert "Aucune photographie datée" in view.stats_label.text()


def test_rebuild_sorts_entries_handles_undated_single_and_equal_timestamps(
    make_timeline,
) -> None:
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    single_proxy = _FakeFilterProxy(
        _FakeTableModel((make_photo("only.jpg", datetime_original=t0), make_photo("nodate.jpg")))
    )
    view = make_timeline(single_proxy)
    assert len(view._entries) == 1
    assert len(view._undated) == 1
    assert view._entries[0]["pos"] == 0.5
    assert view._sessions == [(0, 0)]
    assert "sans date" in view.stats_label.text()

    # Timestamps identiques (Δt == 0) -> répartition régulière 0.0, 0.5, 1.0
    same_ts = (
        make_photo("c.jpg", datetime_original=t0),
        make_photo("a.jpg", datetime_original=t0),
        make_photo("b.jpg", datetime_original=t0),
    )
    cast(_FakeTableModel, single_proxy.sourceModel()).replace_photos(same_ts)
    assert [e["path"] for e in view._entries] == ["a.jpg", "b.jpg", "c.jpg"]
    assert [e["pos"] for e in view._entries] == pytest.approx([0.0, 0.5, 1.0])


def test_compressed_scale_deforms_long_gaps_while_preserving_endpoints(make_timeline) -> None:
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    photos = (
        make_photo("p1.jpg", datetime_original=t0),
        make_photo("p2.jpg", datetime_original=t0 + timedelta(seconds=1)),
        make_photo("p3.jpg", datetime_original=t0 + timedelta(seconds=1001)),
    )
    view = make_timeline(_FakeFilterProxy(_FakeTableModel(photos)))
    assert view._entries[1]["pos"] == pytest.approx(1.0 / 1001.0)

    view.scale_mode.setCurrentIndex(view.scale_mode.findData("compressed"))
    pos_mid = view._entries[1]["pos"]
    assert 0.0 < pos_mid < 1.0
    assert pos_mid > 1.0 / 1001.0
    assert view._entries[-1]["pos"] == pytest.approx(1.0)


def test_incremental_data_changed_and_model_reset_preserve_or_reset_view(
    make_timeline,
) -> None:
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    photos = make_dated_photos(
        6,
        start=t0,
        step_seconds=5.0,
        camera_make="Canon",
        camera_model="R5",
        focal_length_mm=35.0,
    )
    model = _FakeTableModel(photos)
    view = make_timeline(_FakeFilterProxy(model))

    view.zoom(0.4, 0.5)
    saved_v0, saved_v1 = view._view0, view._view1
    assert saved_v1 - saved_v0 == pytest.approx(0.4)

    # Statut seul modifié -> mise à jour en place, zoom préservé.
    model.set_status_codes({"img_001.jpg": "rejected"})
    assert view._by_path["img_001.jpg"]["status"] == "rejected"
    assert (view._view0, view._view1) == (saved_v0, saved_v1)

    # modelReset avec recouvrement des chemins -> zoom préservé.
    model.replace_photos(photos[:4])
    assert (view._view0, view._view1) == (saved_v0, saved_v1)

    # Focale modifiée via dataChanged sur une plage valide -> reconstruction.
    model._photos[0] = make_photo(
        "img_001.jpg",
        datetime_original=t0,
        camera_make="Canon",
        camera_model="R5",
        focal_length_mm=50.0,
    )
    model.dataChanged.emit(
        model.index(0, 0), model.index(len(model._photos) - 1, 0)
    )
    assert len(view._focal_keys) == 2

    # modelReset avec chemins totalement disjoints -> recentrage automatique.
    model.replace_photos(make_dated_photos(3, start=t0, prefix="other_"))
    assert (view._view0, view._view1) == (0.0, 1.0)


def test_model_reset_to_single_overlapping_photo_recenters_zoomed_window(
    make_timeline,
) -> None:
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    photos = make_dated_photos(4, start=t0, step_seconds=5.0)
    model = _FakeTableModel(photos)
    view = make_timeline(_FakeFilterProxy(model))
    view.zoom(0.2, 1.0)
    assert (view._view0, view._view1) == pytest.approx((0.8, 1.0))

    model.replace_photos((photos[0],))

    assert len(view._entries) == 1
    assert view._entries[0]["pos"] == 0.5
    assert (view._view0, view._view1) == (0.0, 1.0)


def test_filter_to_single_photo_outside_zoomed_window_recenters(make_timeline) -> None:
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    photos = (
        make_photo("a.jpg", datetime_original=t0),
        make_photo("b.jpg", datetime_original=t0 + timedelta(seconds=10)),
        make_photo("c.jpg", datetime_original=t0 + timedelta(seconds=20)),
    )
    model = PhotoTableModel()
    proxy = PhotoFilterProxy()
    proxy.setSourceModel(model)
    view = make_timeline(proxy)
    model.set_report(make_report(photos=photos))
    view.zoom(0.2, 1.0)
    assert (view._view0, view._view1) == pytest.approx((0.8, 1.0))

    proxy.set_filter("search_filter", "a.jpg")

    assert proxy.rowCount() == 1
    assert [entry["path"] for entry in view._entries] == ["a.jpg"]
    assert view._entries[0]["pos"] == 0.5
    assert (view._view0, view._view1) == (0.0, 1.0)


def test_structure_detects_sessions_gaps_and_bursts(make_timeline) -> None:
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    # Médiane haute des écarts = 2.0 s -> seuil adaptatif initial = max(30 min, 8 s) = 30 min.
    # Avec 30 min : une seule session, deux trous (20 s et 1200 s) et deux rafales.
    offsets = (
        0.0, 0.5, 1.0,
        3.0, 5.0,
        25.0,
        1225.0, 1230.0,
        1235.0, 1236.0, 1236.8,
    )
    photos = tuple(
        make_photo(f"p{i:02d}.jpg", datetime_original=t0 + timedelta(seconds=sec))
        for i, sec in enumerate(offsets)
    ) + (make_photo("undated.jpg", datetime_original=None),)
    view = make_timeline(_FakeFilterProxy(_FakeTableModel(photos)))
    assert view.session_spin.value() == 30
    assert view._sessions == [(0, 10)]
    assert len(view._gaps) == 2
    assert view._gaps[0][0] == 4
    assert view._gaps[0][1] == pytest.approx(20.0)
    assert view._gaps[1][0] == 5
    assert view._gaps[1][1] == pytest.approx(1200.0)
    assert view._bursts == [(0, 2), (8, 10)]

    # Ramener session_spin à 15 min coupe la session à 1200 s et ne laisse qu'un trou.
    view.session_spin.setValue(15)
    assert view._sessions == [(0, 5), (6, 10)]
    assert len(view._gaps) == 1
    assert view._gaps[0][0] == 4
    assert view._gaps[0][1] == pytest.approx(20.0)

    stats = view.stats_label.text()
    assert "11</b> photo(s) affichée(s)" in stats
    assert "2</b> session(s)" in stats
    assert "1</b> trou(s)" in stats
    assert "2</b> rafale(s)" in stats
    assert "1</b> sans date" in stats

    # Augmenter session_spin à 25 min fusionne les deux sessions et inclut 1200 s comme trou.
    view.session_spin.setValue(25)
    assert view._sessions == [(0, 10)]
    assert len(view._gaps) == 2


def _session_items(view: PhotoTimelineView) -> list[str]:
    return [view.session_mode.itemText(i) for i in range(view.session_mode.count())]


def _two_session_photos() -> tuple[Any, ...]:
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    offsets = (
        0.0, 0.5, 1.0,
        3.0, 5.0,
        25.0,
        1225.0, 1230.0,
        1235.0, 1236.0, 1236.8,
    )
    return tuple(
        make_photo(f"p{i:02d}.jpg", datetime_original=t0 + timedelta(seconds=sec))
        for i, sec in enumerate(offsets)
    )


def test_session_view_isolates_single_session_and_restores_all(make_timeline) -> None:
    view = make_timeline(_FakeFilterProxy(_FakeTableModel(_two_session_photos())))
    view.session_spin.setValue(15)
    assert view._sessions == [(0, 5), (6, 10)]
    assert _session_items(view) == [
        "Session : Toutes",
        "Session : 1  (6)",
        "Session : 2  (5)",
    ]
    assert view.session_mode.currentData() == -1
    assert view._selected_session is None

    # Isolation de la session 2 : axe recalé sur ses 5 photos et sa structure.
    view.session_mode.setCurrentIndex(view.session_mode.findData(1))
    assert view._selected_session == 1
    assert view.session_mode.currentText() == "Session : 2  (5)"
    assert [e["path"] for e in view._entries] == [f"p{i:02d}.jpg" for i in range(6, 11)]
    assert view._sessions == [(0, 4)]
    assert view._session_numbers == [2]
    assert view._gaps == []
    assert view._bursts == [(2, 4)]
    assert view._entries[0]["pos"] == pytest.approx(0.0)
    assert view._entries[-1]["pos"] == pytest.approx(1.0)
    stats = view.stats_label.text()
    assert "5</b> photo(s) affichée(s)" in stats
    assert "<b>Session 2</b>" in stats
    assert "1</b> rafale(s)" in stats
    assert "session(s)" not in stats

    # Isolation de la session 1 : trou et rafale internes conservés.
    view.session_mode.setCurrentIndex(view.session_mode.findData(0))
    assert view._selected_session == 0
    assert view.session_mode.currentText() == "Session : 1  (6)"
    assert [e["path"] for e in view._entries] == [f"p{i:02d}.jpg" for i in range(6)]
    assert view._sessions == [(0, 5)]
    assert view._session_numbers == [1]
    assert view._gaps == [(4, pytest.approx(20.0))]
    assert view._bursts == [(0, 2)]
    assert "<b>Session 1</b>" in view.stats_label.text()

    # Retour à toutes les sessions : structure complète et zoom réinitialisé.
    view.zoom(0.5, 0.5)
    view.session_mode.setCurrentIndex(view.session_mode.findData(-1))
    assert view._selected_session is None
    assert view.session_mode.currentText() == "Session : Toutes"
    assert len(view._entries) == 11
    assert view._sessions == [(0, 5), (6, 10)]
    assert view._session_numbers == [1, 2]
    assert view._gaps == [(4, pytest.approx(20.0))]
    assert view._bursts == [(0, 2), (8, 10)]
    assert (view._view0, view._view1) == (0.0, 1.0)
    stats = view.stats_label.text()
    assert "11</b> photo(s) affichée(s)" in stats
    assert "2</b> session(s)" in stats


def test_session_view_falls_back_and_resets_on_base_change(make_timeline) -> None:
    view = make_timeline(_FakeFilterProxy(_FakeTableModel(_two_session_photos())))
    view.session_spin.setValue(15)
    view.session_mode.setCurrentIndex(view.session_mode.findData(1))
    assert view._selected_session == 1

    # Fusion des deux sessions par le seuil : la session 2 disparaît -> Toutes.
    view.session_spin.setValue(25)
    assert view._selected_session is None
    assert view.session_mode.currentData() == -1
    assert _session_items(view) == ["Session : Toutes", "Session : 1  (11)"]
    assert len(view._entries) == 11

    # Masquage de toutes les photos de la session sélectionnée -> Toutes.
    view.session_spin.setValue(15)
    view.session_mode.setCurrentIndex(view.session_mode.findData(1))
    assert view._selected_session == 1
    proxy = cast(_FakeFilterProxy, view._proxy)
    proxy.hidden_paths = {f"p{i:02d}.jpg" for i in range(6, 11)}
    proxy.invalidate()
    assert view._selected_session is None
    assert _session_items(view) == ["Session : Toutes", "Session : 1  (6)"]
    assert [e["path"] for e in view._entries] == [f"p{i:02d}.jpg" for i in range(6)]
    proxy.hidden_paths = set()
    proxy.invalidate()

    # Changement de base temporelle : la session sélectionnée est abandonnée.
    naive_t0 = datetime(2026, 6, 1, 10, 0, 0)
    aware_t0 = datetime(2026, 6, 1, 8, 0, 0, tzinfo=UTC)
    mixed = (
        make_photo("n0.jpg", datetime_original=naive_t0),
        make_photo("n1.jpg", datetime_original=naive_t0 + timedelta(minutes=1)),
        make_photo("n2.jpg", datetime_original=naive_t0 + timedelta(hours=3)),
        make_photo("a0.jpg", datetime_original=aware_t0),
        make_photo("a1.jpg", datetime_original=aware_t0 + timedelta(minutes=1)),
    )
    mixed_view = make_timeline(_FakeFilterProxy(_FakeTableModel(mixed)))
    assert mixed_view._active_base == NAIVE_BASE
    mixed_view.session_spin.setValue(30)
    assert _session_items(mixed_view) == [
        "Session : Toutes",
        "Session : 1  (2)",
        "Session : 2  (1)",
    ]
    mixed_view.session_mode.setCurrentIndex(mixed_view.session_mode.findData(1))
    assert mixed_view._selected_session == 1
    mixed_view.base_mode.setCurrentIndex(mixed_view.base_mode.findData(AWARE_BASE))
    assert mixed_view._active_base == AWARE_BASE
    assert mixed_view._selected_session is None
    assert mixed_view.session_mode.currentData() == -1
    assert _session_items(mixed_view) == [
        "Session : Toutes",
        "Session : 1  (2)",
    ]


def test_session_view_selection_and_select_path_auto_switch(make_timeline) -> None:
    view = make_timeline(_FakeFilterProxy(_FakeTableModel(_two_session_photos())))
    view.session_spin.setValue(15)
    view.set_shared_selection(True)
    events: list[list[str]] = []
    view.selectionChanged.connect(events.append)

    view.set_selected_paths(["p00.jpg", "p08.jpg"])
    assert view.selected_paths() == ["p00.jpg", "p08.jpg"]
    view.session_mode.setCurrentIndex(view.session_mode.findData(0))
    assert view.selected_paths() == ["p00.jpg"]
    view.session_mode.setCurrentIndex(view.session_mode.findData(1))
    assert view.selected_paths() == ["p08.jpg"]
    assert events == []
    view.session_mode.setCurrentIndex(view.session_mode.findData(-1))
    assert view.selected_paths() == ["p00.jpg", "p08.jpg"]

    # Depuis une session isolée, select_path bascule sur la session cible.
    view.session_mode.setCurrentIndex(view.session_mode.findData(0))
    assert view.select_path("p08.jpg") is True
    assert view._selected_session == 1
    assert view.session_mode.currentData() == 1
    assert [e["path"] for e in view._entries] == [f"p{i:02d}.jpg" for i in range(6, 11)]
    assert view.selected_paths() == ["p08.jpg"]

    # Depuis « Toutes », la cible est déjà visible : pas d'isolement.
    view.session_mode.setCurrentIndex(view.session_mode.findData(-1))
    assert view.select_path("p02.jpg") is True
    assert view._selected_session is None
    assert view.selected_paths() == ["p02.jpg"]


def test_toolbar_combos_share_compact_popup_width_like_gps_map(
    make_timeline, qt_app
) -> None:
    view = make_timeline(_FakeFilterProxy(_FakeTableModel(_two_session_photos())))
    view.session_spin.setValue(15)
    view.show()
    qt_app.processEvents()
    combos = (view.base_mode, view.session_mode, view.color_mode, view.scale_mode)
    assert all(isinstance(combo, _CompactPopupComboBox) for combo in combos)
    for combo in combos:
        combo.showPopup()
        qt_app.processEvents()
        try:
            metrics = QFontMetrics(combo.font())
            widest = max(
                metrics.horizontalAdvance(combo.itemText(i))
                for i in range(combo.count())
            )
            expected = min(widest + _COMBO_POPUP_MARGIN, _COMBO_POPUP_MAX_WIDTH)
            # Le champ fermé et la popup partagent la même largeur compacte.
            assert combo.view().window().width() == pytest.approx(expected, abs=1.0)
            assert combo.sizeHint().width() == pytest.approx(expected, abs=1.0)
            assert combo.minimumSizeHint().width() == pytest.approx(expected, abs=1.0)
        finally:
            combo.hidePopup()
            qt_app.processEvents()


def test_session_gap_initializes_from_dataset_preserves_manual_on_filter_and_expands_max(
    make_timeline,
) -> None:
    t0 = datetime(2026, 6, 1, 8, 0, 0)
    # Écarts de 20 min -> médiane haute = 20 min -> seuil = 80 min.
    slow_photos = tuple(
        make_photo(f"s{i}.jpg", datetime_original=t0 + timedelta(minutes=20 * i))
        for i in range(5)
    )
    model = _FakeTableModel(slow_photos)
    proxy = _FakeFilterProxy(model)
    view = make_timeline(proxy)
    assert view.session_spin.value() == 80
    assert view.session_spin.maximum() == 1440
    assert "max(30 min, 4 × intervalle médian haut)" in view.session_spin.toolTip()
    assert "locales à la frise" in view.session_spin.toolTip()

    # Un réglage manuel n'est pas écrasé lors d'un filtrage ni d'un reset recouvrant.
    view.session_spin.setValue(12)
    proxy.hidden_paths = {"s4.jpg"}
    proxy.invalidate()
    assert view.session_spin.value() == 12
    model.replace_photos(slow_photos[:4])
    assert view.session_spin.value() == 12

    # Un nouveau dossier (chemins disjoints) avec écarts de 12 h -> 48 h = 2880 min :
    # le maximum du spinbox s'agrandit automatiquement.
    proxy.hidden_paths = set()
    proxy.invalidate()
    multi_day = tuple(
        make_photo(f"d{i}.jpg", datetime_original=t0 + timedelta(hours=12 * i))
        for i in range(5)
    )
    model.replace_photos(multi_day)
    assert view.session_spin.value() == 2880
    assert view.session_spin.maximum() == 2880

    # Un autre dossier rapide ramène valeur à 30 min et maximum à 1440 min.
    fast_photos = tuple(
        make_photo(f"f{i}.jpg", datetime_original=t0 + timedelta(seconds=10 * i))
        for i in range(5)
    )
    model.replace_photos(fast_photos)
    assert view.session_spin.value() == 30
    assert view.session_spin.maximum() == 1440


def test_session_gap_uses_full_source_model_and_naive_default(make_timeline) -> None:
    t0 = datetime(2026, 6, 1, 8, 0, 0)
    aware_t0 = datetime(2026, 6, 1, 8, 0, 0, tzinfo=UTC)
    # 5 photos naïves espacées de 20 min (seuil 80 min) + 4 offset-aware espacées de 1 min (30 min).
    mixed_photos = (
        *(
            make_photo(f"n{i}.jpg", datetime_original=t0 + timedelta(minutes=20 * i))
            for i in range(5)
        ),
        *(
            make_photo(f"a{i}.jpg", datetime_original=aware_t0 + timedelta(minutes=i))
            for i in range(4)
        ),
    )
    model = _FakeTableModel(mixed_photos)
    proxy = _FakeFilterProxy(model)
    # Masquer toutes les photos naïves dans le proxy : le calcul doit quand même lire le modèle source.
    proxy.hidden_paths = {f"n{i}.jpg" for i in range(5)}
    view = make_timeline(proxy)
    # Dossier mixte : la base sans fuseau est affichée par défaut (80 min),
    # seuil calculé sur le modèle source complet bien que ses photos soient
    # masquées dans le proxy.
    assert view._active_base == NAIVE_BASE
    assert view.session_spin.value() == 80
    view.base_mode.setCurrentIndex(view.base_mode.findData(AWARE_BASE))
    assert view.session_spin.value() == 30
    view.base_mode.setCurrentIndex(view.base_mode.findData(NAIVE_BASE))
    assert view.session_spin.value() == 80

    # Appel explicite apply_default_session_gap (utilisé par ResultsPanel.begin_report).
    view.session_spin.setValue(10)
    view.apply_default_session_gap(
        tuple(
            make_photo(f"r{i}.jpg", datetime_original=t0 + timedelta(minutes=15 * i))
            for i in range(5)
        )
    )
    assert view.session_spin.value() == 60


# ---------------------------------------------------------------------------
# Bases temporelles (sans fuseau / avec fuseau) et sélecteur
# ---------------------------------------------------------------------------


def _mixed_base_photos(
    naive_count: int = 5, aware_count: int = 4
) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    naive_t0 = datetime(2026, 6, 1, 10, 0, 0)
    aware_t0 = datetime(2026, 6, 1, 8, 0, 0, tzinfo=UTC)
    naive = tuple(
        make_photo(f"n{i}.jpg", datetime_original=naive_t0 + timedelta(minutes=20 * i))
        for i in range(naive_count)
    )
    aware = tuple(
        make_photo(f"a{i}.jpg", datetime_original=aware_t0 + timedelta(minutes=i))
        for i in range(aware_count)
    )
    return naive, aware


def _base_items(view: PhotoTimelineView) -> list[str]:
    return [view.base_mode.itemText(i) for i in range(view.base_mode.count())]


def test_mixed_bases_selector_defaults_to_naive(make_timeline) -> None:
    naive, aware = _mixed_base_photos()
    view = make_timeline(_FakeFilterProxy(_FakeTableModel(naive + aware)))

    assert view.base_bar.isHidden() is False
    assert "Fuseaux mixtes" in view.base_banner_label.text()
    assert _base_items(view) == ["Fuseau : Sans (5)", "Fuseau : Avec (4)"]
    assert view.base_mode.currentText() == "Fuseau : Sans (5)"
    assert view.base_mode.currentData() == NAIVE_BASE
    assert view._active_base == NAIVE_BASE
    assert [e["path"] for e in view._entries] == [f"n{i}.jpg" for i in range(5)]
    assert view._entries[1]["t"] - view._entries[0]["t"] == pytest.approx(1200.0)
    assert view.session_spin.value() == 80
    assert "Vue : <b>Sans fuseau</b> (heure du boîtier)" in view.stats_label.text()
    assert "<b>4 avec fuseau hors axe</b>" in view.stats_label.text()
    assert view._off_axis_note() == "4 avec fuseau hors axe"
    assert (view._view0, view._view1) == (0.0, 1.0)

    # Bascule vers la base avec fuseau : instant réel UTC (1 min).
    view.base_mode.setCurrentIndex(view.base_mode.findData(AWARE_BASE))
    assert view._active_base == AWARE_BASE
    assert view.base_mode.currentText() == "Fuseau : Avec (4)"
    assert view.base_mode.currentData() == AWARE_BASE
    assert [e["path"] for e in view._entries] == [f"a{i}.jpg" for i in range(4)]
    assert view._entries[1]["t"] - view._entries[0]["t"] == pytest.approx(60.0)
    assert view.session_spin.value() == 30
    assert "Vue : <b>Avec fuseau</b> (UTC)" in view.stats_label.text()
    assert "<b>5 sans fuseau hors axe</b>" in view.stats_label.text()
    assert view._off_axis_note() == "5 sans fuseau hors axe"
    assert (view._view0, view._view1) == (0.0, 1.0)

    view.base_mode.setCurrentIndex(view.base_mode.findData(NAIVE_BASE))
    assert view._active_base == NAIVE_BASE
    assert view.session_spin.value() == 80
    assert (view._view0, view._view1) == (0.0, 1.0)

    # Égalité 2/2 : la base sans fuseau est affichée par défaut.
    naive2, aware2 = _mixed_base_photos(naive_count=2, aware_count=2)
    tie_photos = tuple(
        make_photo(f"t_n{i}.jpg", datetime_original=photo.datetime_original)
        for i, photo in enumerate(naive2)
    ) + tuple(
        make_photo(f"t_a{i}.jpg", datetime_original=photo.datetime_original)
        for i, photo in enumerate(aware2)
    )
    tie_view = make_timeline(_FakeFilterProxy(_FakeTableModel(tie_photos)))
    assert _base_items(tie_view) == ["Fuseau : Sans (2)", "Fuseau : Avec (2)"]
    assert tie_view.base_mode.currentData() == NAIVE_BASE
    assert tie_view._active_base == NAIVE_BASE
    assert [e["path"] for e in tie_view._entries] == ["t_n0.jpg", "t_n1.jpg"]

    # Dossier homogène sans fuseau : le combo n'affiche que le type du dataset.
    homogeneous = make_timeline(_FakeFilterProxy(_FakeTableModel(naive)))
    assert _base_items(homogeneous) == ["Fuseau : Sans (5)"]
    assert homogeneous.base_mode.currentData() == NAIVE_BASE
    assert homogeneous._active_base == NAIVE_BASE
    assert homogeneous.base_bar.isHidden() is True
    assert "Vue :" not in homogeneous.stats_label.text()
    assert "hors axe" not in homogeneous.stats_label.text()

    # Dossier homogène avec fuseau : le combo n'affiche que « Avec ».
    homogeneous_aware = make_timeline(_FakeFilterProxy(_FakeTableModel(aware)))
    assert _base_items(homogeneous_aware) == ["Fuseau : Avec (4)"]
    assert homogeneous_aware.base_mode.currentData() == AWARE_BASE
    assert homogeneous_aware._active_base == AWARE_BASE
    assert homogeneous_aware.base_bar.isHidden() is True


def test_mixed_selector_counts_whole_dataset_while_axis_follows_proxy(make_timeline) -> None:
    naive, aware = _mixed_base_photos()
    proxy = _FakeFilterProxy(_FakeTableModel(naive + aware))
    view = make_timeline(proxy)
    assert _base_items(view) == ["Fuseau : Sans (5)", "Fuseau : Avec (4)"]
    assert view._active_base == NAIVE_BASE

    # Filtrage : toutes les photos naïves masquées dans le proxy.
    proxy.hidden_paths = {f"n{i}.jpg" for i in range(5)}
    proxy.invalidate()
    assert _base_items(view) == ["Fuseau : Sans (5)", "Fuseau : Avec (4)"]
    assert view.base_bar.isHidden() is False
    assert view._active_base == NAIVE_BASE
    assert view._entries == []
    text = view.stats_label.text()
    assert "Aucune photographie datée dans la vue courante." in text
    assert "Vue : Sans fuseau (heure du boîtier)." in text
    assert "4 avec fuseau hors axe." in text

    view.base_mode.setCurrentIndex(view.base_mode.findData(AWARE_BASE))
    assert [e["path"] for e in view._entries] == [f"a{i}.jpg" for i in range(4)]
    assert view._off_axis_note() == ""
    assert "hors axe" not in view.stats_label.text()

    # Le retour du filtre ne réinitialise pas la base choisie par l'utilisateur.
    proxy.hidden_paths = set()
    proxy.invalidate()
    assert view._active_base == AWARE_BASE
    assert [e["path"] for e in view._entries] == [f"a{i}.jpg" for i in range(4)]
    assert view._off_axis_note() == "5 sans fuseau hors axe"


def test_per_base_session_thresholds_and_manual_overrides(make_timeline) -> None:
    naive, aware = _mixed_base_photos()
    photos = naive + aware
    view = make_timeline(_FakeFilterProxy(_FakeTableModel(photos)))
    assert view._active_base == NAIVE_BASE
    assert view.session_spin.value() == 80
    view.session_spin.setValue(12)  # réglage manuel propre à « sans fuseau »
    view.base_mode.setCurrentIndex(view.base_mode.findData(AWARE_BASE))
    assert view.session_spin.value() == 30
    view.session_spin.setValue(45)  # réglage manuel propre à « avec fuseau »
    view.base_mode.setCurrentIndex(view.base_mode.findData(NAIVE_BASE))
    assert view.session_spin.value() == 12
    view.base_mode.setCurrentIndex(view.base_mode.findData(AWARE_BASE))
    assert view.session_spin.value() == 45
    view.base_mode.setCurrentIndex(view.base_mode.findData(NAIVE_BASE))
    assert view.session_spin.value() == 12

    # apply_default_session_gap réinitialise les deux bases et efface les overrides.
    view.apply_default_session_gap(photos)
    assert view._active_base == NAIVE_BASE
    assert view.session_spin.value() == 80
    view.base_mode.setCurrentIndex(view.base_mode.findData(AWARE_BASE))
    assert view.session_spin.value() == 30

    # Les bornes du réglage suivent aussi la base active (48 h côté avec fuseau).
    aware_slow = tuple(
        make_photo(
            f"slow{i}.jpg",
            datetime_original=datetime(2026, 6, 1, 8, 0, tzinfo=UTC)
            + timedelta(hours=12 * i),
        )
        for i in range(5)
    )
    slow_photos = naive + aware_slow
    slow_view = make_timeline(_FakeFilterProxy(_FakeTableModel(slow_photos)))
    assert slow_view._active_base == NAIVE_BASE  # mixte -> sans fuseau par défaut
    assert slow_view.session_spin.value() == 80
    assert slow_view.session_spin.maximum() == 1440
    slow_view.base_mode.setCurrentIndex(slow_view.base_mode.findData(AWARE_BASE))
    assert slow_view.session_spin.value() == 2880
    assert slow_view.session_spin.maximum() == 2880


def test_select_path_switches_base_and_shared_selection_is_reapplied(make_timeline) -> None:
    naive, aware = _mixed_base_photos()
    view = make_timeline(_FakeFilterProxy(_FakeTableModel(naive + aware)), show=True)
    view.set_shared_selection(True)
    events: list[list[str]] = []
    view.selectionChanged.connect(events.append)

    view.set_selected_paths(["n0.jpg", "a1.jpg"])
    assert view.selected_paths() == ["n0.jpg"]
    assert events == []
    view.base_mode.setCurrentIndex(view.base_mode.findData(AWARE_BASE))
    assert view.selected_paths() == ["a1.jpg"]
    assert events == []
    view.base_mode.setCurrentIndex(view.base_mode.findData(NAIVE_BASE))
    assert view.selected_paths() == ["n0.jpg"]
    assert events == []

    # Zoom sur la base naïve puis localisation d'une photo avec fuseau :
    # bascule de base (le zoom de l'ancien axe est réinitialisé) et centrage.
    view.zoom(0.2, 0.5)
    shown: list[str] = []
    view.photoSelected.connect(shown.append)
    assert view.select_path("a2.jpg") is True
    assert view._active_base == AWARE_BASE
    assert view.base_mode.currentData() == AWARE_BASE
    assert (view._view0, view._view1) == (0.0, 1.0)
    assert view.selected_paths() == ["a2.jpg"]
    assert shown == ["a2.jpg"]
    assert events[-1] == ["a2.jpg"]

    # Hors sélection partagée, changer de base purge la sélection de l'ancien axe.
    plain = make_timeline(_FakeFilterProxy(_FakeTableModel(naive + aware)))
    plain_events: list[list[str]] = []
    plain.selectionChanged.connect(plain_events.append)
    assert plain.select_path("n0.jpg") is True
    plain_events.clear()
    plain.base_mode.setCurrentIndex(plain.base_mode.findData(AWARE_BASE))
    assert plain._active_base == AWARE_BASE
    assert plain.selected_paths() == []
    assert plain_events == [[]]


def test_tooltips_and_stats_use_wall_clock_or_explicit_utc_by_base(make_timeline) -> None:
    naive_dt = datetime(2026, 6, 1, 10, 0, 0)
    aware_dt = datetime(
        2026, 6, 1, 10, 0, 0, tzinfo=timezone(timedelta(hours=2))
    )
    view = make_timeline(
        _FakeFilterProxy(
            _FakeTableModel(
                (
                    make_photo("n.jpg", datetime_original=naive_dt),
                    make_photo("a.jpg", datetime_original=aware_dt),
                )
            )
        )
    )
    # 1/1 mixte : vue sans fuseau par défaut (heure murale seule).
    assert view._active_base == NAIVE_BASE
    naive_text = view.stats_label.text()
    assert "01/06/2026 10:00" in naive_text
    assert "→" not in naive_text
    assert "0.0 s" not in naive_text
    assert "UTC" not in naive_text
    naive_entry = view._entries[0]
    assert _entry_moment_text(naive_entry) == "01/06/2026 10:00:00"
    assert view.tooltip_of(naive_entry).split("\n")[1] == "01/06/2026 10:00:00"

    view.base_mode.setCurrentIndex(view.base_mode.findData(AWARE_BASE))
    assert view._active_base == AWARE_BASE
    aware_text = view.stats_label.text()
    assert "01/06/2026 08:00 UTC" in aware_text
    assert "→" not in aware_text
    assert "0.0 s" not in aware_text
    aware_entry = view._entries[0]
    expected_aware = "01/06/2026 10:00:00 +02:00 (01/06/2026 08:00:00 UTC)"
    assert _entry_moment_text(aware_entry) == expected_aware
    assert expected_aware in view.tooltip_of(aware_entry)


def test_stats_footer_uses_aligned_time_range_formats(make_timeline) -> None:
    single = make_timeline(
        _FakeFilterProxy(
            _FakeTableModel((
                make_photo(
                    "only.jpg",
                    datetime_original=datetime(2018, 7, 1, 17, 41),
                ),
            ))
        )
    )
    single_text = single.stats_label.text()
    assert single_text.endswith("· 01/07/2018 17:41")
    assert "0.0 s" not in single_text
    assert "→" not in single_text

    pair = make_timeline(
        _FakeFilterProxy(
            _FakeTableModel((
                make_photo(
                    "a.jpg",
                    datetime_original=datetime(2026, 6, 1, 10, 0),
                ),
                make_photo(
                    "b.jpg",
                    datetime_original=datetime(2026, 6, 1, 14, 26),
                ),
            ))
        )
    )
    assert "01/06/2026 10:00 → 14:26 (4 h 26)" in pair.stats_label.text()


def test_suspicious_dates_remain_plotted_on_timeline_axis(make_timeline) -> None:
    photos = (
        make_photo("old.jpg", datetime_original=datetime(1999, 1, 1, 10, 0, 0)),
        make_photo("ok1.jpg", datetime_original=datetime(2026, 6, 1, 10, 0, 0)),
        make_photo("ok2.jpg", datetime_original=datetime(2026, 6, 1, 10, 5, 0)),
    )
    view = make_timeline(_FakeFilterProxy(_FakeTableModel(photos)))
    assert [e["path"] for e in view._entries] == ["old.jpg", "ok1.jpg", "ok2.jpg"]
    # Seuil adaptatif par base aligné sur la Carte GPS / le HTML (date suspecte exclue du calcul).
    assert view.session_spin.value() == 30


# ---------------------------------------------------------------------------
# Couleurs, légende, infobulle & nom du dataset
# ---------------------------------------------------------------------------


def test_color_modes_html_escaping_and_tooltips(make_timeline) -> None:
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    photos = (
        make_photo(
            "kept.jpg",
            datetime_original=t0,
            camera_make="Cam<A&B>",
            camera_model="M1",
            focal_length_mm=35.5,
            gps=make_gps(),
        ),
        make_photo(
            "rej.jpg",
            datetime_original=t0 + timedelta(seconds=2),
            camera_make="Cam2",
            camera_model="M2",
            focal_length_mm=None,
        ),
        make_photo("bad.jpg", datetime_original=t0 + timedelta(seconds=4)),
    )
    model = _PublicTableModel(
        photos,
        statuses={"kept.jpg": "kept", "rej.jpg": "rejected", "bad.jpg": "unusable"},
        findings={"kept.jpg": ("f1",), "rej.jpg": ("f2",)},
        severities={"kept.jpg": "problematique", "rej.jpg": "attention"},
    )
    view = make_timeline(_FakeFilterProxy(model))

    first_row = view.layout().itemAt(0).layout()
    assert first_row.itemAt(0).widget() is view.base_mode
    assert first_row.itemAt(1).widget() is view.session_mode
    assert first_row.itemAt(2).widget() is view.color_mode

    view.color_mode.setCurrentIndex(view.color_mode.findData("status"))
    assert view.color_of(view._by_path["kept.jpg"]) == "#22c55e"
    assert view.color_of(view._by_path["rej.jpg"]) == "#ef4444"
    assert view.color_of(view._by_path["bad.jpg"]) == "#6b7280"

    view.color_mode.setCurrentIndex(view.color_mode.findData("severity"))
    assert view.color_of(view._by_path["kept.jpg"]) == "#ef4444"
    assert view.color_of(view._by_path["rej.jpg"]) == "#e6ea08"
    assert view.color_of(view._by_path["bad.jpg"]) == "#9aa3b2"

    view.color_mode.setCurrentIndex(view.color_mode.findData("gps"))
    assert view.color_of(view._by_path["kept.jpg"]) == "#4cc9f0"
    assert view.color_of(view._by_path["rej.jpg"]) == "#6b7280"

    view.color_mode.setCurrentIndex(view.color_mode.findData("camera"))
    assert "&lt;A&amp;B&gt;" in view.legend_label.text()
    assert view.color_of(view._by_path["kept.jpg"]) == "#f72585"

    view.color_mode.setCurrentIndex(view.color_mode.findData("focal"))
    assert "35,5 mm" in view.legend_label.text()
    assert "inconnue" in view.legend_label.text()

    tip_kept = view.tooltip_of(view._by_path["kept.jpg"])
    assert "kept.jpg" in tip_kept
    assert "35,5 mm" in tip_kept
    tip_bad = view.tooltip_of(view._by_path["bad.jpg"])
    assert "Appareil : —" in tip_bad
    assert "Focale : —" in tip_bad


def test_camera_color_mode_merges_case_variants(make_timeline) -> None:
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    view = make_timeline(
        _FakeFilterProxy(
            _FakeTableModel(
                (
                    make_photo(
                        "a.jpg",
                        datetime_original=t0,
                        camera_make="Canon",
                        camera_model="EOS R5",
                    ),
                    make_photo(
                        "b.jpg",
                        datetime_original=t0 + timedelta(seconds=5),
                        camera_make="CANON",
                        camera_model="EOS R5",
                    ),
                )
            )
        )
    )
    view.color_mode.setCurrentIndex(view.color_mode.findData("camera"))
    assert view._camera_keys == ["canon eos r5"]
    assert view.color_of(view._by_path["a.jpg"]) == view.color_of(view._by_path["b.jpg"])
    legend = view.legend_label.text()
    assert legend.count("■") == 1
    assert "Canon EOS R5 (2)" in legend


def test_tooltip_escapes_exif_and_path_html(make_timeline) -> None:
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    view = make_timeline(
        _FakeFilterProxy(
            _FakeTableModel((
                make_photo(
                    "a&b.jpg",
                    datetime_original=t0,
                    camera_make="<b>Canon</b>",
                    camera_model="R5",
                ),
            ))
        )
    )

    tip = view.tooltip_of(view._entries[0])

    assert "<b>" not in tip
    assert "&lt;b&gt;Canon&lt;/b&gt;" in tip
    assert "a&amp;b.jpg" in tip


def test_dataset_name_override_visibility_and_gallery_fallback(
    make_timeline, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1. Visibilité logique même sur widget non affiché (isVisibleTo)
    standalone = make_timeline()
    standalone.set_source_path(tmp_path / "MonDataset")
    assert standalone.dataset_label.text() == "MonDataset"
    assert standalone.dataset_label.isVisibleTo(standalone) is True
    standalone.set_dataset_name("  Autre  ")
    assert standalone.dataset_label.text() == "Autre"
    standalone.set_dataset_name("")
    standalone.set_source_path(None)
    assert standalone.dataset_label.isVisibleTo(standalone) is False

    # 2. Repli automatique sur PhotoGalleryView._source_path dans la fenêtre parente
    class _StubGallery(QWidget):
        def __init__(self, source_path: Path | None, parent: QWidget | None = None) -> None:
            super().__init__(parent)
            self._source_path = source_path

    monkeypatch.setattr(tv_mod, "PhotoGalleryView", _StubGallery)
    parent = QWidget()
    layout = QVBoxLayout(parent)
    gallery = _StubGallery(Path("/tmp/chantier_nord"), parent)
    layout.addWidget(gallery)
    view = make_timeline(parent=parent, show=False)
    layout.addWidget(view)
    parent.resize(920, 420)
    parent.show()
    QApplication.processEvents()

    assert view._resolved_dataset_name() == "chantier_nord"
    assert view.dataset_label.text() == "chantier_nord"
    assert view.dataset_label.isVisible()


# ---------------------------------------------------------------------------
# Zoom, pan, curseurs, bascules et sélection
# ---------------------------------------------------------------------------


def test_zoom_pan_sliders_and_hide_rejected(make_timeline) -> None:
    photos = make_dated_photos(5, step_seconds=10.0)
    model = _FakeTableModel(photos, statuses={"img_002.jpg": "rejected"})
    view = make_timeline(_FakeFilterProxy(model))

    view.zoom_slider.setValue(40)
    assert view._view1 - view._view0 == pytest.approx(0.4)
    assert view.position_slider.isEnabled()

    view.position_slider.setValue(view._POSITION_STEPS)
    assert view._view1 == pytest.approx(1.0)
    assert view._view0 == pytest.approx(0.6)

    view.pan(-2.0)
    assert view._view0 == pytest.approx(0.0)
    assert view._view1 == pytest.approx(0.4)

    selection_events: list[list[str]] = []
    view.selectionChanged.connect(selection_events.append)
    view.select_entry(0, False)
    view.select_entry(1, True)
    assert view.selected_paths() == ["img_001.jpg", "img_002.jpg"]

    view.hide_rejected_check.setChecked(True)
    assert view.selected_paths() == ["img_001.jpg"]
    assert selection_events[-1] == ["img_001.jpg"]
    assert "4</b> photo(s) affichée(s)" in view.stats_label.text()
    assert "1</b> rejetée(s)" in view.stats_label.text()

    view.reset_view()
    assert (view._view0, view._view1) == (0.0, 1.0)
    assert not view.position_slider.isEnabled()
    assert view.zoom_slider.value() == 100


def test_selection_guards_and_range(make_timeline) -> None:
    photos = make_dated_photos(4, step_seconds=10.0)
    model = _FakeTableModel(photos, statuses={"img_002.jpg": "rejected"})
    view = make_timeline(_FakeFilterProxy(model), show=True)

    selected_signals: list[str] = []
    view.photoSelected.connect(selected_signals.append)

    view.select_entry(-1, False)
    view.select_entry(99, False)
    assert view.selected_paths() == []
    assert selected_signals == []

    view.hide_rejected_check.setChecked(True)
    view.select_entry(1, False)
    assert view.selected_paths() == []

    view.select_entry(0, False)
    view.select_entry(2, True)
    assert view.selected_paths() == ["img_001.jpg", "img_003.jpg"]
    view.select_entry(0, True)
    assert view.selected_paths() == ["img_003.jpg"]

    # Clic simple sur l'unique photographie déjà sélectionnée : désélection.
    view.select_entry(2, False)
    assert view.selected_paths() == []

    # +1 px : _x_of(1.0) peut dépasser légèrement plot.right() par arrondi.
    view.select_range(
        float(view._canvas._plot.left()) - 1.0,
        float(view._canvas._plot.right()) + 1.0,
        False,
    )
    assert view.selected_paths() == ["img_001.jpg", "img_003.jpg", "img_004.jpg"]
    # Clic simple sur une photographie d'une sélection multiple :
    # elle devient l'unique photographie sélectionnée.
    view.select_entry(2, False)
    assert view.selected_paths() == ["img_003.jpg"]

    # Clic simple sur une photographie non sélectionnée : elle remplace la sélection.
    view.select_entry(0, False)
    assert view.selected_paths() == ["img_001.jpg"]

    # Ctrl+clic sur une photographie sélectionnée en sélection multiple :
    # seule celle-ci est retirée, les autres restent sélectionnées.
    view.select_range(
        float(view._canvas._plot.left()) - 1.0,
        float(view._canvas._plot.right()) + 1.0,
        False,
    )
    view.select_entry(2, True)
    assert view.selected_paths() == ["img_001.jpg", "img_004.jpg"]

    view.clear_selection()
    assert view.selected_paths() == []


def test_set_selected_paths_is_silent_and_filters_undated_or_hidden(make_timeline) -> None:
    photos = make_dated_photos(3, step_seconds=10.0) + (
        make_photo("undated.jpg", datetime_original=None),
    )
    model = _FakeTableModel(photos, statuses={"img_002.jpg": "rejected"})
    view = make_timeline(_FakeFilterProxy(model), show=True)
    selection_events: list[list[str]] = []
    view.selectionChanged.connect(selection_events.append)
    view.set_shared_selection(True)

    view.set_selected_paths(
        ["img_001.jpg", "img_002.jpg", "undated.jpg", "absent.jpg"]
    )
    assert view.selected_paths() == ["img_001.jpg", "img_002.jpg"]
    assert selection_events == []

    # En mode partagé, « Masquer rejetées » purge l'affichage sans émettre.
    view.hide_rejected_check.setChecked(True)
    assert view.selected_paths() == ["img_001.jpg"]
    assert selection_events == []
    view.set_selected_paths(["img_001.jpg", "img_002.jpg"])
    assert view.selected_paths() == ["img_001.jpg"]

    view.hide_rejected_check.setChecked(False)
    view.set_selected_paths(["img_001.jpg", "img_002.jpg"])
    assert view.selected_paths() == ["img_001.jpg", "img_002.jpg"]
    assert selection_events == []


def test_select_path_centers_preserves_zoom_and_reveals_rejected(make_timeline) -> None:
    photos = make_dated_photos(4, step_seconds=10.0) + (
        make_photo("undated.jpg", datetime_original=None),
    )
    model = _FakeTableModel(photos, statuses={"img_002.jpg": "rejected"})
    view = make_timeline(_FakeFilterProxy(model), show=True)

    selected_signals: list[str] = []
    selection_events: list[list[str]] = []
    view.photoSelected.connect(selected_signals.append)
    view.selectionChanged.connect(selection_events.append)

    # Fenêtre zoomée à droite, la cible rejetée est hors vue et masquée.
    view.zoom(0.2, 1.0)
    assert (view._view0, view._view1) == pytest.approx((0.8, 1.0))
    view.hide_rejected_check.setChecked(True)

    assert view.select_path("img_002.jpg") is True
    assert view.hide_rejected_check.isChecked() is False
    assert view._hide_rejected is False
    assert view.selected_paths() == ["img_002.jpg"]
    assert selected_signals[-1] == "img_002.jpg"
    assert selection_events[-1] == ["img_002.jpg"]

    # Zoom conservé (0.2) et cible centrée dans la fenêtre.
    target_pos = view._by_path["img_002.jpg"]["pos"]
    assert view._view1 - view._view0 == pytest.approx(0.2)
    assert (view._view0 + view._view1) / 2.0 == pytest.approx(target_pos)

    # Chemin inconnu ou sans date : refus sans modifier la sélection.
    assert view.select_path("absent.jpg") is False
    assert view.select_path("undated.jpg") is False
    assert view.selected_paths() == ["img_002.jpg"]


# ---------------------------------------------------------------------------
# Rendu canvas, interactions souris/molette et menu contextuel
# ---------------------------------------------------------------------------


def test_canvas_paints_all_shapes_and_empty_states(make_timeline, qt_app) -> None:
    view = make_timeline(show=True)
    view.set_model(None)
    empty_image = view._canvas.grab().toImage()
    assert view._entries == []
    assert view.stats_label.text() == "Aucune photographie datée dans la vue courante."

    undated_proxy = _FakeFilterProxy(_FakeTableModel((make_photo("u.jpg"),)))
    view.set_model(undated_proxy)
    qt_app.processEvents()
    undated_image = view._canvas.grab().toImage()
    assert len(view._undated) == 1
    assert undated_image != empty_image

    # 10 appareils distincts -> couvre les 8 formes _TIMELINE_SHAPES + sessions/trous/rafales
    shape_indices: set[int] = set()
    real_draw_shape = view.draw_shape

    def spy_draw_shape(painter, x, y, entry, color, selected) -> None:
        shape_indices.add(view._bucket(entry) % len(tv_mod._TIMELINE_SHAPES))
        real_draw_shape(painter, x, y, entry, color, selected)

    view.draw_shape = spy_draw_shape
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    offsets = (0.0, 0.3, 0.6, 5.0, 7.0, 30.0, 1200.0, 1205.0, 1210.0, 1215.0)
    photos = tuple(
        make_photo(
            f"c{i}.jpg",
            datetime_original=t0 + timedelta(seconds=sec),
            camera_make=f"Make{i}",
            camera_model=f"Model{i}",
        )
        for i, sec in enumerate(offsets)
    )
    model = _FakeTableModel(photos, statuses={"c3.jpg": "rejected"})
    view.set_model(_FakeFilterProxy(model))
    view.color_mode.setCurrentIndex(view.color_mode.findData("camera"))
    view.select_entry(0, False)
    view._canvas._hover = 1
    qt_app.processEvents()

    assert shape_indices == set(range(len(tv_mod._TIMELINE_SHAPES)))
    assert view._sessions and view._gaps and view._bursts
    assert not view._canvas.grab().isNull()


def test_selected_marks_are_ten_percent_taller(make_timeline, qt_app) -> None:
    photos = make_dated_photos(2, step_seconds=5.0)
    view = make_timeline(_FakeFilterProxy(_FakeTableModel(photos)), show=True)
    canvas = view._canvas
    observed: dict[str, tuple[bool, float]] = {}
    real_draw_shape = view.draw_shape

    def spy_draw_shape(painter, x, y, entry, color, selected) -> None:
        observed[entry["path"]] = (selected, y)
        real_draw_shape(painter, x, y, entry, color, selected)

    view.draw_shape = spy_draw_shape
    view.clear_selection()
    qt_app.processEvents()
    canvas.grab()
    assert {path: flag for path, (flag, _y) in observed.items()} == {
        "img_001.jpg": False,
        "img_002.jpg": False,
    }
    unselected_y = observed["img_001.jpg"][1]
    unselected_height = canvas._baseline - (unselected_y + 4)
    assert unselected_height == pytest.approx(view._mark_height)

    # Sélection unique : la marque sélectionnée mesure 110 % de la hauteur non sélectionnée.
    observed.clear()
    view.select_entry(1, False)
    qt_app.processEvents()
    canvas.grab()
    assert observed["img_001.jpg"][0] is False
    selected_flag, selected_y = observed["img_002.jpg"]
    assert selected_flag is True
    assert unselected_y - selected_y == pytest.approx(
        view._mark_height * (tv_mod._SELECTED_MARK_HEIGHT_FACTOR - 1.0)
    )
    selected_height = canvas._baseline - (selected_y + 4)
    assert selected_height == pytest.approx(unselected_height * 1.10)

    # Sélection multiple : chaque marque sélectionnée est agrandie de 10 %.
    observed.clear()
    view.select_entry(0, False)
    view.select_entry(1, True)
    qt_app.processEvents()
    canvas.grab()
    assert len(observed) == 2
    assert all(flag is True for flag, _y in observed.values())
    for _flag, y in observed.values():
        assert canvas._baseline - (y + 4) == pytest.approx(view._mark_height * 1.10)

    # Clic simple sur une photographie d'une sélection multiple : elle reste
    # l'unique sélectionnée (110 %), les autres reviennent à la hauteur normale.
    observed.clear()
    view.select_entry(0, False)
    qt_app.processEvents()
    canvas.grab()
    assert view.selected_paths() == ["img_001.jpg"]
    assert observed["img_001.jpg"][0] is True
    assert observed["img_002.jpg"][0] is False
    assert canvas._baseline - (observed["img_001.jpg"][1] + 4) == pytest.approx(
        view._mark_height * 1.10
    )
    assert canvas._baseline - (observed["img_002.jpg"][1] + 4) == pytest.approx(
        view._mark_height
    )

    # Clic simple sur l'unique photographie sélectionnée : désélection, retour à 100 %.
    observed.clear()
    view.select_entry(0, False)
    qt_app.processEvents()
    canvas.grab()
    assert view.selected_paths() == []
    assert observed["img_001.jpg"][0] is False
    assert observed["img_002.jpg"][0] is False
    for _flag, y in observed.values():
        assert canvas._baseline - (y + 4) == pytest.approx(view._mark_height)


def test_canvas_mouse_drag_pan_double_click_wheel_and_focus_out(
    make_timeline, qt_app
) -> None:
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    photos = (
        make_photo("p0.jpg", datetime_original=t0),
        make_photo("p1.jpg", datetime_original=t0 + timedelta(seconds=100)),
    )
    view = make_timeline(_FakeFilterProxy(_FakeTableModel(photos)), show=True)
    canvas = view._canvas

    pt0 = _entry_click_point(view, 0)
    QTest.mouseClick(canvas, Qt.LeftButton, Qt.NoModifier, pt0)
    assert view.selected_paths() == ["p0.jpg"]
    # Second clic simple sur la photographie déjà sélectionnée -> désélection.
    QTest.mouseClick(canvas, Qt.LeftButton, Qt.NoModifier, pt0)
    assert view.selected_paths() == []

    pt1 = _entry_click_point(view, 1)
    _send_mouse_move(canvas, pt1)
    assert canvas._hover == 1
    assert "p1.jpg" in canvas.toolTip()
    _send_mouse_move(canvas, QPoint(5, 5))
    assert canvas._hover == -1
    assert canvas.toolTip() == ""

    # Ctrl+clic -> sélection multiple ; clic simple sur une photographie
    # sélectionnée -> elle devient l'unique photographie sélectionnée.
    QTest.mouseClick(canvas, Qt.LeftButton, Qt.NoModifier, pt0)
    QTest.mouseClick(canvas, Qt.LeftButton, Qt.ControlModifier, pt1)
    assert view.selected_paths() == ["p0.jpg", "p1.jpg"]
    QTest.mouseClick(canvas, Qt.LeftButton, Qt.NoModifier, pt1)
    assert view.selected_paths() == ["p1.jpg"]
    # Clic simple sur l'unique photographie sélectionnée -> désélection.
    QTest.mouseClick(canvas, Qt.LeftButton, Qt.NoModifier, pt1)
    assert view.selected_paths() == []

    # Glisser gauche -> select_range ne sélectionne que p1
    y_mid = pt0.y()
    x_start = canvas._plot.left() + 20
    x_end = canvas._plot.right() + 5
    QTest.mousePress(canvas, Qt.LeftButton, Qt.NoModifier, QPoint(x_start, y_mid))
    _send_mouse_move(canvas, QPoint(x_end, y_mid), buttons=Qt.LeftButton)
    QTest.mouseRelease(canvas, Qt.LeftButton, Qt.NoModifier, QPoint(x_end, y_mid))
    assert view.selected_paths() == ["p1.jpg"]

    # Perte de focus pendant un glisser -> annule la bande en cours
    QTest.mousePress(canvas, Qt.LeftButton, Qt.NoModifier, QPoint(x_start, y_mid))
    _send_mouse_move(canvas, QPoint(x_start + 30, y_mid), buttons=Qt.LeftButton)
    QApplication.sendEvent(canvas, QFocusEvent(QEvent.Type.FocusOut))
    assert canvas._band_start is None and canvas._band_end is None
    QTest.mouseRelease(canvas, Qt.LeftButton, Qt.NoModifier, QPoint(x_start + 30, y_mid))

    # Molette haut -> zoom avant
    wheel_up = QWheelEvent(
        QPointF(pt0),
        QPointF(canvas.mapToGlobal(pt0)),
        QPoint(0, 0),
        QPoint(0, 120),
        Qt.NoButton,
        Qt.NoModifier,
        Qt.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(canvas, wheel_up)
    assert wheel_up.isAccepted()
    assert view._view1 - view._view0 < 1.0

    # Shift + glisser -> pan
    before_v0 = view._view0
    QTest.mousePress(canvas, Qt.LeftButton, Qt.ShiftModifier, QPoint(200, y_mid))
    _send_mouse_move(
        canvas, QPoint(120, y_mid), buttons=Qt.LeftButton, modifiers=Qt.ShiftModifier
    )
    QTest.mouseRelease(canvas, Qt.LeftButton, Qt.NoModifier, QPoint(120, y_mid))
    assert view._view0 > before_v0

    # Double-clic -> recentre
    QTest.mouseDClick(canvas, Qt.LeftButton, Qt.NoModifier, QPoint(200, y_mid))
    qt_app.processEvents()
    assert (view._view0, view._view1) == (0.0, 1.0)

    # Molette sur frise vide ignorée
    view.set_model(None)
    wheel_empty = QWheelEvent(
        QPointF(50, 50),
        QPointF(canvas.mapToGlobal(QPoint(50, 50))),
        QPoint(0, 0),
        QPoint(0, 120),
        Qt.NoButton,
        Qt.NoModifier,
        Qt.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(canvas, wheel_empty)
    assert not wheel_empty.isAccepted()


def test_context_menu_actions_and_rejections_locked_asymmetry(
    make_timeline, fake_menu
) -> None:
    photos = make_dated_photos(3, step_seconds=5.0)
    model = _FakeTableModel(photos)
    proxy = _FakeFilterProxy(model, rejections_locked=False)
    view = make_timeline(proxy, show=True)

    emitted: list[tuple[list[str], bool]] = []
    view.rejectionRequested.connect(lambda paths, rej: emitted.append((list(paths), rej)))
    shown_in_table: list[str] = []
    view.showInTableRequested.connect(shown_in_table.append)
    shown_in_gallery: list[str] = []
    view.showInGalleryRequested.connect(shown_in_gallery.append)
    shown_in_gps: list[str] = []
    view.showInGpsMapRequested.connect(shown_in_gps.append)

    # Sans sélection : aucune action d'état ni « Afficher dans le tableau », seulement le recentrage.
    fake_menu.return_text = ""
    view.show_context_menu(-1, QPoint(0, 0))
    states = fake_menu.instances[-1].states
    assert "Rejeter la sélection" not in states
    assert "Conserver la sélection" not in states
    assert "Afficher dans le tableau" not in states
    assert "Afficher dans la galerie" not in states
    assert "Localiser dans la carte GPS" not in states
    assert states["Recentrer la frise"] is True
    assert not any("sélectionnée(s)" in label or label == "Aucune sélection" for label in states)

    # Photo non rejetée : seule « Rejeter la sélection (1) » est affichée, puis les actions de navigation avant le recentrage.
    fake_menu.return_text = "Rejeter la sélection (1)"
    view.show_context_menu(1, QPoint(0, 0))
    states = fake_menu.instances[-1].states
    assert states["Rejeter la sélection (1)"] is True
    assert "Conserver la sélection (1)" not in states
    assert "Rejeter la sélection" not in states
    assert states["Afficher dans le tableau"] is True
    assert states["Afficher dans la galerie"] is True
    assert states["Localiser dans la carte GPS"] is False
    labels = list(states)
    assert labels.index("Afficher dans le tableau") + 1 == labels.index("Afficher dans la galerie")
    assert labels.index("Afficher dans la galerie") + 1 == labels.index("Localiser dans la carte GPS")
    assert labels.index("Localiser dans la carte GPS") + 1 == labels.index("Recentrer la frise")
    assert emitted[-1] == (["img_002.jpg"], True)

    # Photo rejetée : seule « Conserver la sélection (1) » est affichée.
    model.set_status_codes({"img_002.jpg": PhotoStatus.REJECTED.value})
    assert view._entries[1]["status"] == PhotoStatus.REJECTED.value
    fake_menu.return_text = "Conserver la sélection (1)"
    view.show_context_menu(1, QPoint(0, 0))
    states = fake_menu.instances[-1].states
    assert "Rejeter la sélection (1)" not in states
    assert states["Conserver la sélection (1)"] is True
    assert emitted[-1] == (["img_002.jpg"], False)

    # « Afficher dans le tableau » et « Afficher dans la galerie » émettent le chemin sélectionné.
    fake_menu.return_text = "Afficher dans le tableau"
    view.show_context_menu(1, QPoint(0, 0))
    assert shown_in_table == ["img_002.jpg"]
    fake_menu.return_text = "Afficher dans la galerie"
    view.show_context_menu(1, QPoint(0, 0))
    assert shown_in_gallery == ["img_002.jpg"]

    # Verrouillage Doublons : « Rejeter la sélection (1) » reste affichée mais désactivée.
    model.set_status_codes({"img_002.jpg": PhotoStatus.TO_REVIEW.value})
    proxy.rejections_locked = True
    fake_menu.return_text = None
    previous_emissions = len(emitted)
    view.show_context_menu(1, QPoint(0, 0))
    states = fake_menu.instances[-1].states
    assert states["Rejeter la sélection (1)"] is False
    assert "Conserver la sélection (1)" not in states
    assert states["Afficher dans le tableau"] is True
    assert states["Afficher dans la galerie"] is True
    assert len(emitted) == previous_emissions

    # Sélection mixte (une rejetée + une non rejetée) : les deux actions avec compteur, sans « Afficher dans le tableau ».
    model.set_status_codes(
        {
            "img_001.jpg": PhotoStatus.REJECTED.value,
            "img_002.jpg": PhotoStatus.TO_REVIEW.value,
        }
    )
    proxy.rejections_locked = False
    view.select_entry(0, False)
    view.select_entry(1, True)
    assert len(view.selected_paths()) == 2
    fake_menu.return_text = "Rejeter la sélection (2)"
    view.show_context_menu(1, QPoint(0, 0))
    states = fake_menu.instances[-1].states
    assert states["Rejeter la sélection (2)"] is True
    assert states["Conserver la sélection (2)"] is True
    assert "Rejeter la sélection" not in states
    assert "Conserver la sélection" not in states
    assert "Afficher dans le tableau" not in states
    assert "Afficher dans la galerie" not in states
    assert "Localiser dans la carte GPS" not in states
    assert emitted[-1] == (["img_001.jpg", "img_002.jpg"], True)

    fake_menu.return_text = "Conserver la sélection (2)"
    view.show_context_menu(1, QPoint(0, 0))
    assert emitted[-1] == (["img_001.jpg", "img_002.jpg"], False)

    # Toutes rejetées en sélection multiple : seule « Conserver la sélection (2) ».
    model.set_status_codes({"img_002.jpg": PhotoStatus.REJECTED.value})
    fake_menu.return_text = None
    view.show_context_menu(1, QPoint(0, 0))
    states = fake_menu.instances[-1].states
    assert states["Conserver la sélection (2)"] is True
    assert "Rejeter la sélection (2)" not in states
    assert "Afficher dans le tableau" not in states
    assert "Afficher dans la galerie" not in states
    assert "Localiser dans la carte GPS" not in states

    # Clic droit hors sélection : retour à une sélection unique avec compteur (1).
    view.show_context_menu(2, QPoint(0, 0))
    states = fake_menu.instances[-1].states
    assert states["Rejeter la sélection (1)"] is True
    assert "Conserver la sélection (1)" not in states
    assert states["Afficher dans le tableau"] is True
    assert states["Afficher dans la galerie"] is True
    assert states["Localiser dans la carte GPS"] is False
    assert "Rejeter la sélection (3)" not in states

    view.zoom(0.3, 0.5)
    fake_menu.return_text = "Recentrer la frise"
    view.show_context_menu(1, QPoint(0, 0))
    assert (view._view0, view._view1) == (0.0, 1.0)


def test_context_menu_gps_entry_enabled_and_emits(make_timeline, fake_menu) -> None:
    photos = make_dated_photos(2, step_seconds=5.0)
    photos = (
        replace(photos[0], gps=make_gps(), gps_state=GpsState.OK),
        photos[1],
    )
    proxy = _FakeFilterProxy(_FakeTableModel(photos))
    view = make_timeline(proxy, show=True)
    shown: list[str] = []
    view.showInGpsMapRequested.connect(shown.append)

    # Photographie géolocalisée : l'entrée est active, juste sous « Afficher dans le tableau ».
    fake_menu.return_text = "Localiser dans la carte GPS"
    view.show_context_menu(0, QPoint(0, 0))
    states = fake_menu.instances[-1].states
    assert states["Rejeter la sélection (1)"] is True
    assert states["Afficher dans le tableau"] is True
    assert states["Afficher dans la galerie"] is True
    assert states["Localiser dans la carte GPS"] is True
    labels = list(states)
    assert labels.index("Afficher dans le tableau") + 1 == labels.index("Afficher dans la galerie")
    assert labels.index("Afficher dans la galerie") + 1 == labels.index("Localiser dans la carte GPS")
    assert labels.index("Localiser dans la carte GPS") + 1 == labels.index("Recentrer la frise")
    assert shown == ["img_001.jpg"]

    # Photographie sans GPS : entrée affichée mais désactivée, aucune émission.
    fake_menu.return_text = None
    view.show_context_menu(1, QPoint(0, 0))
    states = fake_menu.instances[-1].states
    assert states["Localiser dans la carte GPS"] is False
    assert shown == ["img_001.jpg"]

    # Sélection multiple : entrée absente.
    view.select_entry(0, False)
    view.select_entry(1, True)
    view.show_context_menu(0, QPoint(0, 0))
    states = fake_menu.instances[-1].states
    assert "Localiser dans la carte GPS" not in states
    assert "Afficher dans le tableau" not in states
    assert "Afficher dans la galerie" not in states


# ---------------------------------------------------------------------------
# Export PNG
# ---------------------------------------------------------------------------


def test_export_png_cancel_invalid_name_and_success(
    make_timeline, modal_dialogs, tmp_path: Path
) -> None:
    proxy = _FakeFilterProxy(_FakeTableModel(make_dated_photos(4, step_seconds=3.0)))
    # Test volontairement sans show=True pour exercer la mise en page hors écran.
    view = make_timeline(proxy, show=False)
    view.set_dataset_name("chantier_test")

    modal_dialogs.save_file_result = ("", "")
    view.export_png()
    assert [m[0] for m in modal_dialogs.recorded] == ["QFileDialog.save"]

    modal_dialogs.recorded.clear()
    modal_dialogs.save_file_result = (str(tmp_path / "..."), "Image PNG (*.png)")
    view.export_png()
    assert any(
        kind == "QMessageBox.warning" and title == "Export impossible"
        for kind, title, _ in modal_dialogs.recorded
    )

    modal_dialogs.recorded.clear()
    target_no_ext = tmp_path / "exports" / "ma_frise"
    modal_dialogs.save_file_result = (str(target_no_ext), "Image PNG (*.png)")
    view.export_png()

    expected_file = tmp_path / "exports" / "ma_frise.png"
    assert expected_file.is_file()
    assert expected_file.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert view._last_export_dir == str(expected_file.parent)
    assert view._default_export_path() == str(expected_file.parent / "frise_temporelle.png")
    assert any(
        kind == "QMessageBox.information" and title == "Frise exportée"
        for kind, title, _ in modal_dialogs.recorded
    )


def test_export_png_handles_null_image_and_writer_failure(
    make_timeline, modal_dialogs, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    view = make_timeline(_FakeFilterProxy(_FakeTableModel(make_dated_photos(2))), show=True)
    modal_dialogs.save_file_result = (str(tmp_path / "out.png"), "Image PNG (*.png)")

    monkeypatch.setattr(QImageWriter, "write", lambda _self, _img: False)
    monkeypatch.setattr(QImageWriter, "errorString", lambda _self: "disque plein")
    view.export_png()
    warnings = [msg for kind, _, msg in modal_dialogs.recorded if kind == "QMessageBox.warning"]
    assert len(warnings) == 1
    assert "disque plein" in warnings[0]

    class _NullQImageFactory:
        Format = QImage.Format

        def __call__(self, *_args: Any, **_kwargs: Any) -> QImage:
            return QImage()

    modal_dialogs.recorded.clear()
    monkeypatch.setattr(tv_mod, "QImage", _NullQImageFactory())
    view.export_png()
    warnings = [msg for kind, _, msg in modal_dialogs.recorded if kind == "QMessageBox.warning"]
    assert len(warnings) == 1
    assert "Mémoire insuffisante" in warnings[0]


# ---------------------------------------------------------------------------
# Intégration réelle avec PhotoTableModel & PhotoFilterProxy
# ---------------------------------------------------------------------------


def test_integration_with_real_table_model_and_filter_proxy(
    make_timeline, fake_menu
) -> None:
    model = PhotoTableModel()
    proxy = PhotoFilterProxy()
    proxy.setSourceModel(model)
    view = make_timeline(proxy, show=True)

    t0 = datetime(2026, 1, 1, 10, 0, 0)
    photos = (
        make_photo("a.jpg", datetime_original=t0, camera_model="Canon", focal_length_mm=35.0),
        make_photo(
            "b.jpg",
            datetime_original=t0 + timedelta(seconds=1),
            camera_model="Canon",
            focal_length_mm=35.0,
        ),
        make_photo(
            "c.jpg",
            datetime_original=t0 + timedelta(seconds=2),
            camera_model="Nikon",
            focal_length_mm=50.0,
        ),
        make_photo(
            "d.jpg",
            datetime_original=t0 + timedelta(seconds=120),
            camera_model="Nikon",
            focal_length_mm=50.0,
        ),
        make_photo("undated.jpg", datetime_original=None),
    )
    model.set_report(make_report(photos=photos))

    assert len(view._entries) == 4
    assert len(view._undated) == 1
    assert view._sessions == [(0, 3)]
    assert view._gaps == [(2, 118.0)]
    assert view._bursts == [(0, 2)]

    # Infobulle réelle (fr_number sans décimale inutile + display_status_label)
    tooltip = view.tooltip_of(view._entries[0])
    assert "a.jpg" in tooltip
    assert "Canon" in tooltip
    assert "35 mm" in tooltip
    assert "Conservée" in tooltip

    # Mutation via PhotoTableModel.set_status_code -> dataChanged -> mise à jour frise
    model.set_status_code("a.jpg", PhotoStatus.REJECTED.value)
    assert view._entries[0]["status"] == PhotoStatus.REJECTED.value

    # Verrouillage doublons via PhotoFilterProxy.set_rejections_locked
    proxy.set_rejections_locked(True)
    fake_menu.return_text = None
    # b.jpg non rejetée : « Rejeter la sélection (1) » affichée mais désactivée.
    view.show_context_menu(1, QPoint(10, 10))
    states = fake_menu.instances[-1].states
    assert states["Rejeter la sélection (1)"] is False
    assert "Conserver la sélection (1)" not in states
    # a.jpg rejetée : seule « Conserver la sélection (1) » est proposée, active.
    view.show_context_menu(0, QPoint(10, 10))
    states = fake_menu.instances[-1].states
    assert "Rejeter la sélection (1)" not in states
    assert states["Conserver la sélection (1)"] is True
    proxy.set_rejections_locked(False)