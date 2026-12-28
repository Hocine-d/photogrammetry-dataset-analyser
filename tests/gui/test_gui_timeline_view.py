"""Tests unitaires, d'intégration et offscreen de ``gui/timeline_view.py``."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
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
from PySide6.QtGui import QFocusEvent, QImage, QImageWriter, QMouseEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu, QVBoxLayout, QWidget

import gui.timeline_view as tv_mod
from core.models import GpsState, PhotoStatus
from gui.results_view import PhotoFilterProxy, PhotoTableModel
from gui.timeline_view import (
    PhotoTimelineView,
    _entry_severity,
    _fmt_local,
    _fmt_span,
    _fmt_tick,
    _focal_key,
    _painter_scope,
    _photo_epoch,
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
            (0, "0.0 s"),
            (12.34, "12.3 s"),
            (89.99, "90.0 s"),
            (90, "2 min"),
            (3590, "59 min"),
            (3599, "59 min"),
            (3600, "1 h 00"),
            (3661, "1 h 01"),
            (172799, "47 h 59"),
            (172800, "2.0 j"),
            (-5, "0.0 s"),
            (float("nan"), "—"),
            (float("inf"), "—"),
            ("abc", "—"),
        ],
    )
    def test_fmt_span(self, seconds: Any, expected: str) -> None:
        assert _fmt_span(seconds) == expected

    def test_fmt_local_protects_aberrant_dates(self) -> None:
        assert _fmt_local(0, "%Y") == datetime.fromtimestamp(0).strftime("%Y")
        assert _fmt_local(10**20, "%Y") == "—"

    def test_fmt_tick_scales(self) -> None:
        epoch = datetime(2026, 1, 1, 12, 30, 45).timestamp()
        assert _fmt_tick(epoch, 60) == datetime.fromtimestamp(epoch).strftime("%H:%M:%S")
        assert _fmt_tick(epoch, 600) == datetime.fromtimestamp(epoch).strftime("%H:%M")
        assert _fmt_tick(epoch, 200_000) == datetime.fromtimestamp(epoch).strftime("%d/%m %H:%M")
        assert _fmt_tick(epoch, 5_000_000) == datetime.fromtimestamp(epoch).strftime("%d/%m/%y")

    def test_photo_epoch_supports_several_representations_and_rejects_invalid(self) -> None:
        moment = datetime(2026, 1, 1, 10, 0, 0)
        assert _photo_epoch(make_photo(datetime_original=moment)) == moment.timestamp()
        assert _photo_epoch(make_photo(datetime_original=None)) is None
        assert _photo_epoch(make_photo(datetime_original=True)) is None
        assert _photo_epoch(make_photo(datetime_original="2026-01-01T10:00:00")) == moment.timestamp()
        assert _photo_epoch(
            make_photo(datetime_original="2026-01-01T10:00:00Z")
        ) == datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC).timestamp()
        assert _photo_epoch(make_photo(datetime_original="pas une date")) is None
        assert _photo_epoch(make_photo(datetime_original=12.5)) == 12.5
        assert _photo_epoch(make_photo(datetime_original=10)) == 10.0
        assert _photo_epoch(make_photo(datetime_original=float("nan"))) is None
        assert _photo_epoch(make_photo(datetime_original=float("inf"))) is None

        class _BadStamp:
            def timestamp(self) -> float:
                raise OverflowError("hors plage")

        class _InfStamp:
            def timestamp(self) -> float:
                return float("inf")

        assert _photo_epoch(make_photo(datetime_original=_BadStamp())) is None
        assert _photo_epoch(make_photo(datetime_original=_InfStamp())) is None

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
    # Session 1 : rafale (0, 0.5, 1.0 s), régulier (3, 5 s), puis trou de 20 s.
    # Rupture de session à 1200 s (> 15 min = 900 s).
    # Session 2 : paire isolée (1225, 1230), puis rafale de 3 en fin de frise (1235, 1236, 1236.8).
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
    assert view._sessions == [(0, 5), (6, 10)]
    assert len(view._gaps) == 1
    assert view._gaps[0][0] == 4
    assert view._gaps[0][1] == pytest.approx(20.0)
    assert view._bursts == [(0, 2), (8, 10)]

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


# ---------------------------------------------------------------------------
# Couleurs, légende, infobulle & nom du dataset
# ---------------------------------------------------------------------------


def test_color_modes_palettes_html_escaping_and_tooltips(make_timeline) -> None:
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
    view.palette_mode.setCurrentIndex(view.palette_mode.findData("Océan"))
    assert view.color_of(view._by_path["kept.jpg"]) in (
        "#38bdf8", "#22d3ee", "#2dd4bf", "#60a5fa",
        "#818cf8", "#a5b4fc", "#0ea5e9", "#67e8f9",
    )

    view.color_mode.setCurrentIndex(view.color_mode.findData("focal"))
    assert "35,5 mm" in view.legend_label.text()
    assert "inconnue" in view.legend_label.text()

    tip_kept = view.tooltip_of(view._by_path["kept.jpg"])
    assert "kept.jpg" in tip_kept
    assert "35,5 mm" in tip_kept
    tip_bad = view.tooltip_of(view._by_path["bad.jpg"])
    assert "Appareil : —" in tip_bad
    assert "Focale : —" in tip_bad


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