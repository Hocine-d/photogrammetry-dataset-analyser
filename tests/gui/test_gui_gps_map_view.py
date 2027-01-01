"""Tests Qt (offscreen) de gui/gps_map_view.py et de son câblage dans ResultsPanel."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QFontMetrics, QMouseEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QToolTip

from core.decisions import DecisionStore
from core.models import GpsState, PhotoStatus, ReadResult, Scope, Severity
from gui import APP_STYLESHEET
from gui import gps_map_view as gps_map_mod
from gui.gps_map_view import PhotoGpsMapView, _interpolate_palette
from tests.factories import (
    make_duplicate_group_plan,
    make_duplicate_plan,
    make_finding,
    make_gps,
    make_photo,
    make_report,
)
from tests.gui.results_view_helpers import column_position


@pytest.fixture
def make_gps_view(qt_app) -> Iterator[Callable[[], PhotoGpsMapView]]:
    """Fabrique de PhotoGpsMapView avec nettoyage Qt garanti."""
    created: list[PhotoGpsMapView] = []

    def _create() -> PhotoGpsMapView:
        view = PhotoGpsMapView()
        view.resize(820, 560)
        created.append(view)
        return view

    yield _create

    for view in reversed(created):
        view.close()
        view.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qt_app.processEvents()


def _install_menu_spy(
    monkeypatch: pytest.MonkeyPatch,
    *,
    trigger_prefix: str | None = None,
) -> list[tuple[str, bool]]:
    """Remplace gps_map_mod.QMenu par une sous-classe sans boucle modale."""
    captured: list[tuple[str, bool]] = []

    class _FakeMenu(QMenu):
        def exec(self, *_args, **_kwargs):
            captured.clear()
            target = None
            for act in self.actions():
                if act.isSeparator():
                    continue
                captured.append((act.text(), act.isEnabled()))
                if trigger_prefix is not None and act.text().startswith(
                    trigger_prefix
                ):
                    target = act
            if target is not None and target.isEnabled():
                target.trigger()
            return target

    monkeypatch.setattr(gps_map_mod, "QMenu", _FakeMenu)
    return captured


def _open_context_menu(
    canvas,
    monkeypatch: pytest.MonkeyPatch,
    *,
    trigger_prefix: str | None = None,
) -> list[tuple[str, bool]]:
    """Installe l'espion QMenu, ouvre le menu du canevas et retourne ses entrées."""
    captured = _install_menu_spy(monkeypatch, trigger_prefix=trigger_prefix)
    canvas.show_context_menu(QPoint(0, 0), QPointF(0, 0))
    return captured


def _screen_point_of(view: PhotoGpsMapView, relative_path: str) -> QPoint:
    pt = view._projection.points_by_path[relative_path]
    return view.canvas._world_to_screen(pt.east_m, pt.north_m).toPoint()


def _drag_mouse(
    canvas,
    start: QPoint,
    end: QPoint,
    *,
    button: Qt.MouseButton = Qt.LeftButton,
    modifiers: Qt.KeyboardModifier = Qt.NoModifier,
) -> None:
    QTest.mousePress(canvas, button, modifiers, start)
    QApplication.sendEvent(
        canvas,
        QMouseEvent(
            QEvent.MouseMove,
            QPointF(end),
            QPointF(end),
            QPointF(canvas.mapToGlobal(end)),
            Qt.NoButton,
            button,
            modifiers,
        ),
    )
    QTest.mouseRelease(canvas, button, modifiers, end)


def _send_wheel(canvas, pos: QPointF, angle_y: int) -> None:
    event = QWheelEvent(
        pos,
        QPointF(canvas.mapToGlobal(pos.toPoint())),
        QPoint(0, 0),
        QPoint(0, angle_y),
        Qt.NoButton,
        Qt.NoModifier,
        Qt.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(canvas, event)


def _hover_at(canvas, pos: QPoint) -> None:
    QApplication.sendEvent(
        canvas,
        QMouseEvent(
            QEvent.MouseMove,
            QPointF(pos),
            QPointF(pos),
            QPointF(canvas.mapToGlobal(pos)),
            Qt.NoButton,
            Qt.NoButton,
            Qt.NoModifier,
        ),
    )


# ------------------------------------------------------------------ États initiaux & cadrage
def test_initial_empty_and_incomplete_gps_states_render(
    make_gps_view, qt_app
) -> None:
    view = make_gps_view()
    assert view.selected_paths() == []
    assert view.color_combo.currentText() == "Couleur : Statut"
    assert view.color_combo.currentData() == "Statut"
    assert [
        view.color_combo.itemText(i) for i in range(view.color_combo.count())
    ] == [
        "Couleur : Statut",
        "Altitude",
        "Chronologie",
        "Appareil",
        "Focale",
        "Niveau",
    ]
    assert not view.include_outliers_checkbox.isEnabled()
    assert view.track_checkbox.isChecked()
    assert view.grid_checkbox.isChecked()
    assert view.grid_checkbox.text() == "Grille"
    assert not view.hide_rejected_checkbox.isChecked()
    assert view.dataset_label.text() == ""
    assert view.stats_label.text() == "0 photographie géolocalisée."

    view.show()
    qt_app.processEvents()
    photos = [
        make_photo("no_gps.jpg"),
        make_photo("incomplete.jpg", gps_state=GpsState.INCOMPLETE),
    ]
    view.set_data(photos, source_path=Path("mon_dataset"))
    qt_app.processEvents()
    pixmap = view.grab()

    assert not pixmap.isNull()
    assert view._projection.incomplete_gps_count == 1
    assert view.dataset_label.text() == "mon_dataset"
    assert "0 / 2" in view.stats_label.text()
    assert view.legend_label.text() == ""

    view.set_source_path(None)
    assert view.dataset_label.text() == ""


def test_single_point_colocated_points_and_constant_altitude(
    make_gps_view, qt_app
) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    photos = [
        make_photo(
            "a.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3522, altitude_m=120.0),
        ),
        make_photo(
            "b.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3522, altitude_m=None),
        ),
    ]
    view.set_data(photos, source_path=Path("site_statique"))
    qt_app.processEvents()
    pixmap = view.grab()

    assert not pixmap.isNull()
    assert view.canvas._px_per_m > 0.0
    assert "2 / 2 photos GPS" in view.stats_label.text()
    assert "alt. 120.0–120.0" in view.stats_label.text()

    view.color_combo.setCurrentText("Altitude")
    by_path = view.canvas._nodes_by_path
    assert by_path["a.jpg"].color == _interpolate_palette("Spectral", 0.5)
    assert by_path["b.jpg"].color == QColor("#6b7280")


def test_fit_view_deferred_when_canvas_too_narrow_then_runs_on_resize(
    make_gps_view, qt_app
) -> None:
    view = make_gps_view()
    view.canvas.setFixedSize(20, 320)
    view.show()
    qt_app.processEvents()
    assert view.canvas.width() == 20

    photos = [
        make_photo("a.jpg", gps=make_gps(latitude=48.8566, longitude=2.3522)),
        make_photo("b.jpg", gps=make_gps(latitude=48.8576, longitude=2.3532)),
    ]
    view.set_data(photos)
    assert view.canvas._needs_fit is True

    view.canvas.setFixedSize(800, 500)
    qt_app.processEvents()
    assert view.canvas.width() == 800
    assert view.canvas._needs_fit is False
    assert view.canvas._px_per_m > 1.0


# ------------------------------------------------------------------ Couleurs, légende & pistes
def test_color_modes_palette_and_profile_severity_exclusion(
    make_gps_view, qt_app
) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    photos = [
        make_photo(
            "kept.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3522, altitude_m=50.0),
            camera_make="DJI",
            camera_model="Mavic 3",
            focal_length_mm=24.0,
            datetime_original=t0,
        ),
        make_photo(
            "attn.jpg",
            gps=make_gps(latitude=48.8567, longitude=2.3523, altitude_m=100.0),
            camera_make="Sony",
            camera_model="A7R",
            focal_length_mm=35.2,
            datetime_original=t0 + timedelta(seconds=10),
        ),
        make_photo(
            "warn.jpg",
            gps=make_gps(latitude=48.8568, longitude=2.3524, altitude_m=150.0),
            camera_make="Sony",
            camera_model="A7R",
            focal_length_mm=35.4,
            datetime_original=t0 + timedelta(seconds=20),
        ),
        make_photo(
            "prob.jpg",
            gps=make_gps(latitude=48.8569, longitude=2.3525, altitude_m=200.0),
            camera_make="Canon",
            camera_model="R5",
            focal_length_mm=50.0,
            datetime_original=t0 + timedelta(seconds=30),
        ),
        make_photo(
            "info.jpg",
            gps=make_gps(latitude=48.8570, longitude=2.3526, altitude_m=250.0),
            camera_make="Nikon",
            camera_model="Z7",
            focal_length_mm=85.0,
            datetime_original=t0 + timedelta(seconds=40),
        ),
        make_photo(
            "unusable.jpg",
            gps=make_gps(latitude=48.8571, longitude=2.3527, altitude_m=None),
            read_result=ReadResult.UNREADABLE,
            camera_make=None,
            camera_model=None,
            focal_length_mm=None,
            datetime_original=None,
        ),
    ]
    report = make_report(
        photos=photos,
        findings=[
            # Constat PROFILE : doit être ignoré pour la sévérité par photo
            make_finding(
                rule_id="capture_span",
                severity=Severity.PROBLEMATIQUE,
                affected=["kept.jpg"],
                scope=Scope.DATASET,
            ),
            make_finding(
                rule_id="exif_warning",
                severity=Severity.ATTENTION,
                affected=["attn.jpg", "warn.jpg"],
            ),
            # Cumul avec exif_warning : la sévérité la plus grave (AVERTISSEMENT) l'emporte
            make_finding(
                rule_id="iso_high",
                severity=Severity.AVERTISSEMENT,
                affected=["warn.jpg"],
            ),
            make_finding(
                rule_id="aperture_high",
                severity=Severity.PROBLEMATIQUE,
                affected=["prob.jpg"],
            ),
            make_finding(
                rule_id="slow_shutter",
                severity=Severity.INFORMATION,
                affected=["info.jpg"],
            ),
        ],
    )
    view.set_report(report)
    view._statuses = {
        "kept.jpg": PhotoStatus.KEPT,
        "attn.jpg": PhotoStatus.KEPT,
        "warn.jpg": PhotoStatus.REJECTED,
        "prob.jpg": PhotoStatus.KEPT,
        "info.jpg": PhotoStatus.KEPT,
        "unusable.jpg": PhotoStatus.UNUSABLE,
    }
    view._rebuild_scene(preserve_view=False)
    qt_app.processEvents()

    # Sélecteur Palette retiré : palette Spectral fixe
    assert not hasattr(view, "palette_combo")

    # Mode Statut (défaut)
    by_path = view.canvas._nodes_by_path
    assert by_path["kept.jpg"].color == QColor("#22c55e")
    assert by_path["warn.jpg"].color == QColor("#ef4444")
    assert by_path["unusable.jpg"].color == QColor("#6b7280")
    assert "Conservée" in view.legend_label.text()
    assert "Rejetée" in view.legend_label.text()
    assert "Non exploitable" in view.legend_label.text()

    # Mode Niveau : capture_span (PROFILE) exclu → kept.jpg reste vert (aucun signalement)
    view.color_combo.setCurrentText("Niveau")
    by_path = view.canvas._nodes_by_path
    assert by_path["kept.jpg"].color == QColor("#22c55e")
    assert by_path["attn.jpg"].color == QColor("#e6ea08")
    assert by_path["warn.jpg"].color == QColor("#f59e0b")
    assert by_path["prob.jpg"].color == QColor("#ef4444")
    assert by_path["info.jpg"].color == QColor("#38bdf8")
    assert "Problématique" in view.legend_label.text()
    assert "Aucun signalement" in view.legend_label.text()

    # Altitude (palette fixe Spectral)
    view.color_combo.setCurrentText("Altitude")
    by_path = view.canvas._nodes_by_path
    assert by_path["kept.jpg"].color == _interpolate_palette("Spectral", 0.0)
    assert by_path["info.jpg"].color == _interpolate_palette("Spectral", 1.0)
    assert by_path["unusable.jpg"].color == QColor("#6b7280")

    # Chronologie
    view.color_combo.setCurrentText("Chronologie")
    by_path = view.canvas._nodes_by_path
    assert by_path["kept.jpg"].color == _interpolate_palette("Spectral", 0.0)
    assert by_path["info.jpg"].color == _interpolate_palette("Spectral", 1.0)
    assert by_path["unusable.jpg"].color == QColor("#6b7280")

    # Appareil & Focale : catégories distinctes, arrondi entier (35.2 / 35.4 → 35 mm)
    view.color_combo.setCurrentText("Appareil")
    by_path = view.canvas._nodes_by_path
    assert by_path["unusable.jpg"].color == QColor("#6b7280")
    assert by_path["attn.jpg"].color == by_path["warn.jpg"].color
    assert (
        len(
            {
                by_path["prob.jpg"].color.name(),
                by_path["kept.jpg"].color.name(),
                by_path["info.jpg"].color.name(),
                by_path["attn.jpg"].color.name(),
            }
        )
        == 4
    )

    view.color_combo.setCurrentText("Focale")
    by_path = view.canvas._nodes_by_path
    assert by_path["unusable.jpg"].color == QColor("#6b7280")
    assert by_path["attn.jpg"].color == by_path["warn.jpg"].color
    assert (
        len(
            {
                by_path["kept.jpg"].color.name(),
                by_path["attn.jpg"].color.name(),
                by_path["prob.jpg"].color.name(),
                by_path["info.jpg"].color.name(),
            }
        )
        == 4
    )
    assert "35\u00a0mm" in view.legend_label.text()
    assert not view.grab().isNull()


def test_camera_color_mode_merges_case_variants(make_gps_view, qt_app) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    photos = [
        make_photo(
            "a.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3522),
            camera_make="Canon",
            camera_model="EOS R5",
        ),
        make_photo(
            "b.jpg",
            gps=make_gps(latitude=48.8568, longitude=2.3524),
            camera_make="CANON",
            camera_model="EOS R5",
        ),
    ]
    view.set_data(photos)
    view.color_combo.setCurrentText("Appareil")
    by_path = view.canvas._nodes_by_path
    assert by_path["a.jpg"].color == by_path["b.jpg"].color
    legend = view.legend_label.text()
    assert legend.count("●") == 1
    assert "Canon EOS R5" in legend


def test_legend_escapes_html_and_truncates_categories(make_gps_view, qt_app) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    names = ["<Cam> & Co", "Cam B", "Cam C", "Cam D", "Cam E", "Cam F"]
    photos = [
        make_photo(
            f"p{i}.jpg",
            gps=make_gps(latitude=48.8566 + i * 0.0001, longitude=2.3522),
            camera_make=None,
            camera_model=name,
        )
        for i, name in enumerate(names)
    ]
    view.set_data(photos)
    view.color_combo.setCurrentText("Appareil")
    legend = view.legend_label.text()

    assert legend.count("●") == 5
    assert "<Cam>" not in legend
    assert "&lt;Cam&gt; &amp; Co" in legend


def test_hide_rejected_splits_track_and_toggles_layers(
    make_gps_view, monkeypatch: pytest.MonkeyPatch, qt_app
) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    photos = [
        make_photo(
            "p1.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3522),
            datetime_original=t0,
        ),
        make_photo(
            "p2.jpg",
            gps=make_gps(latitude=48.8568, longitude=2.3524),
            datetime_original=t0 + timedelta(seconds=5),
        ),
        make_photo(
            "p3.jpg",
            gps=make_gps(latitude=48.8570, longitude=2.3526),
            datetime_original=t0 + timedelta(seconds=10),
        ),
        make_photo(
            "p4.jpg",
            gps=make_gps(latitude=48.8572, longitude=2.3528),
            datetime_original=t0 + timedelta(seconds=15),
        ),
    ]
    view.set_data(
        photos,
        statuses={
            "p1.jpg": PhotoStatus.KEPT,
            "p2.jpg": PhotoStatus.REJECTED,
            "p3.jpg": PhotoStatus.KEPT,
            "p4.jpg": PhotoStatus.KEPT,
        },
    )
    qt_app.processEvents()

    polylines: list[int] = []
    monkeypatch.setattr(
        view.canvas,
        "_draw_polyline_with_arrows",
        lambda _painter, pts: polylines.append(len(pts)),
    )

    polylines.clear()
    view.grab()
    assert polylines == [4]

    # Masquer p2.jpg coupe la piste : p1 est isolé, seul le segment p3-p4 reste tracé
    view.hide_rejected_checkbox.setChecked(True)
    qt_app.processEvents()
    assert {n.point.relative_path for n in view.canvas._visible_nodes} == {
        "p1.jpg",
        "p3.jpg",
        "p4.jpg",
    }
    polylines.clear()
    view.grab()
    assert polylines == [2]

    # Désactiver la piste supprime toute polyligne
    view.track_checkbox.setChecked(False)
    qt_app.processEvents()
    polylines.clear()
    view.grab()
    assert polylines == []

    # Désactiver la grille reste propre au rendu
    view.grid_checkbox.setChecked(False)
    qt_app.processEvents()
    assert view.canvas._show_grid is False
    assert not view.grab().isNull()


def test_track_checkbox_tooltip_explains_adaptive_session_gap(make_gps_view) -> None:
    view = make_gps_view()
    tooltip = view.track_checkbox.toolTip()
    assert "max(30 min, 4 × intervalle médian haut)" in tooltip
    assert "Profil" in tooltip
    assert "rapport HTML" in tooltip


def test_outlier_checkbox_toggles_framing_and_resets_on_clean_dataset(
    make_gps_view, qt_app
) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    photos = [
        make_photo("c1.jpg", gps=make_gps(latitude=48.8566, longitude=2.3522)),
        make_photo("c2.jpg", gps=make_gps(latitude=48.8568, longitude=2.3524)),
        make_photo("c3.jpg", gps=make_gps(latitude=48.8567, longitude=2.3523)),
        make_photo("c4.jpg", gps=make_gps(latitude=48.8569, longitude=2.3525)),
        make_photo("glitch.jpg", gps=make_gps(latitude=0.0, longitude=0.0)),
    ]
    view.set_data(photos)
    qt_app.processEvents()

    assert view.include_outliers_checkbox.isEnabled()
    assert not view.include_outliers_checkbox.isChecked()
    assert "1 point(s) éloigné(s)" in view.stats_label.text()
    px_cluster = view.canvas._px_per_m

    view.include_outliers_checkbox.setChecked(True)
    qt_app.processEvents()
    assert view.canvas._px_per_m < px_cluster / 100.0

    # Chargement d'un dataset propre : la case se décoche et se désactive
    view.set_data(photos[:3])
    assert not view.include_outliers_checkbox.isEnabled()
    assert not view.include_outliers_checkbox.isChecked()

    # preserve_view=True sur un dataset propre conserve zoom et centre
    view.canvas._px_per_m = 42.0
    view.canvas._center_east_m = 5.0
    view.canvas._center_north_m = -3.0
    view.set_data(photos[:3], preserve_view=True)
    assert view.canvas._px_per_m == pytest.approx(42.0)
    assert view.canvas._center_east_m == pytest.approx(5.0)
    assert view.canvas._center_north_m == pytest.approx(-3.0)


# ------------------------------------------------------------------ Interactions souris
def test_mouse_click_radius_ctrl_click_micro_drag_and_box_selection(
    make_gps_view, qt_app
) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    photos = [
        make_photo("a.jpg", gps=make_gps(latitude=48.8566, longitude=2.3522)),
        make_photo("b.jpg", gps=make_gps(latitude=48.8576, longitude=2.3522)),
        make_photo("c.jpg", gps=make_gps(latitude=48.8566, longitude=2.3532)),
    ]
    emitted: list[list[str]] = []
    view.selectionChanged.connect(emitted.append)

    view.set_data(photos)
    qt_app.processEvents()

    sp_a = _screen_point_of(view, "a.jpg")
    sp_b = _screen_point_of(view, "b.jpg")
    sp_c = _screen_point_of(view, "c.jpg")

    # Rayon de capture (9 px) : dedans à ~8 px, dehors à ~10 px
    QTest.mouseClick(
        view.canvas, Qt.LeftButton, Qt.NoModifier, QPoint(sp_a.x() + 8, sp_a.y())
    )
    assert view.selected_paths() == ["a.jpg"]
    QTest.mouseClick(
        view.canvas, Qt.LeftButton, Qt.NoModifier, QPoint(sp_a.x() + 10, sp_a.y())
    )
    assert view.selected_paths() == []

    # Micro-glisser (< 4 px) : traité comme un clic simple
    _drag_mouse(view.canvas, sp_a, QPoint(sp_a.x() + 2, sp_a.y() + 1))
    assert view.selected_paths() == ["a.jpg"]

    # Ctrl+clic sur b.jpg → ajoute ; Ctrl+clic dans le vide → conserve
    QTest.mouseClick(view.canvas, Qt.LeftButton, Qt.ControlModifier, sp_b)
    assert set(view.selected_paths()) == {"a.jpg", "b.jpg"}
    QTest.mouseClick(view.canvas, Qt.LeftButton, Qt.ControlModifier, QPoint(8, 8))
    assert set(view.selected_paths()) == {"a.jpg", "b.jpg"}

    # Ctrl+clic à nouveau sur a.jpg → retire
    QTest.mouseClick(view.canvas, Qt.LeftButton, Qt.ControlModifier, sp_a)
    assert view.selected_paths() == ["b.jpg"]

    # Clic simple dans le vide → vide la sélection
    QTest.mouseClick(view.canvas, Qt.LeftButton, Qt.NoModifier, QPoint(8, 8))
    assert view.selected_paths() == []

    # Sélection rectangulaire englobant a.jpg et b.jpg uniquement
    _drag_mouse(
        view.canvas,
        QPoint(min(sp_a.x(), sp_b.x()) - 20, min(sp_a.y(), sp_b.y()) - 20),
        QPoint(max(sp_a.x(), sp_b.x()) + 20, max(sp_a.y(), sp_b.y()) + 20),
    )
    assert view.selected_paths() == ["a.jpg", "b.jpg"]

    # Ctrl + sélection rectangulaire sur c.jpg → ajout cumulatif
    _drag_mouse(
        view.canvas,
        QPoint(sp_c.x() - 20, sp_c.y() - 20),
        QPoint(sp_c.x() + 20, sp_c.y() + 20),
        modifiers=Qt.ControlModifier,
    )
    assert emitted[-1] == ["a.jpg", "b.jpg", "c.jpg"]

    # clear_selection() vide la sélection sans émettre selectionChanged
    emitted_count = len(emitted)
    view.clear_selection()
    assert view.selected_paths() == []
    assert len(emitted) == emitted_count


def test_mouse_pan_wheel_zoom_fit_button_and_double_click_recenter(
    make_gps_view, qt_app
) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()

    # Molette sur scène vide : sans effet ni erreur
    _send_wheel(view.canvas, QPointF(200.0, 200.0), 120)
    assert view.canvas._px_per_m == pytest.approx(1.0)

    photos = [
        make_photo("a.jpg", gps=make_gps(latitude=48.8566, longitude=2.3522)),
        make_photo("b.jpg", gps=make_gps(latitude=48.8576, longitude=2.3532)),
    ]
    view.set_data(photos)
    qt_app.processEvents()

    initial_scale = view.canvas._px_per_m
    initial_center_e = view.canvas._center_east_m
    initial_center_n = view.canvas._center_north_m

    # Zoom avant ancré sur un point excentré
    cursor = QPointF(220.0, 180.0)
    before_e, before_n = view.canvas._screen_to_world(cursor.x(), cursor.y())
    _send_wheel(view.canvas, cursor, 120)
    assert view.canvas._px_per_m == pytest.approx(initial_scale * 1.2)
    after_e, after_n = view.canvas._screen_to_world(cursor.x(), cursor.y())
    assert after_e == pytest.approx(before_e, abs=1e-6)
    assert after_n == pytest.approx(before_n, abs=1e-6)

    # Zoom arrière puis delta nul
    _send_wheel(view.canvas, cursor, -120)
    assert view.canvas._px_per_m == pytest.approx(initial_scale)
    _send_wheel(view.canvas, cursor, 0)
    assert view.canvas._px_per_m == pytest.approx(initial_scale)

    # Bornes de zoom
    view.canvas._px_per_m = 4900.0
    _send_wheel(view.canvas, cursor, 120)
    assert view.canvas._px_per_m == pytest.approx(5000.0)
    view.canvas._px_per_m = 1.1e-5
    _send_wheel(view.canvas, cursor, -120)
    assert view.canvas._px_per_m == pytest.approx(1e-5)
    view.fit_button.click()

    # Shift+glisser (pan) puis bouton Recentrer
    _drag_mouse(
        view.canvas,
        QPoint(300, 250),
        QPoint(360, 210),
        button=Qt.LeftButton,
        modifiers=Qt.ShiftModifier,
    )
    assert view.canvas._center_east_m != pytest.approx(initial_center_e)
    assert view.canvas._center_north_m != pytest.approx(initial_center_n)
    view.fit_button.click()
    assert view.canvas._px_per_m == pytest.approx(initial_scale)
    assert view.canvas._center_east_m == pytest.approx(initial_center_e)
    assert view.canvas._center_north_m == pytest.approx(initial_center_n)

    # Clic milieu (pan) puis double-clic → recentrage
    _drag_mouse(
        view.canvas,
        QPoint(300, 250),
        QPoint(250, 290),
        button=Qt.MiddleButton,
    )
    assert view.canvas._center_east_m != pytest.approx(initial_center_e)
    QTest.mouseDClick(view.canvas, Qt.LeftButton, Qt.NoModifier, QPoint(400, 280))
    assert view.canvas._px_per_m == pytest.approx(initial_scale)
    assert view.canvas._center_east_m == pytest.approx(initial_center_e)
    assert view.canvas._center_north_m == pytest.approx(initial_center_n)


def test_hover_tooltip_escapes_html_groups_overlaps_and_flags_outlier(
    make_gps_view, monkeypatch: pytest.MonkeyPatch, qt_app
) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    photos = [
        make_photo(
            f"shot_{i}.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3522, altitude_m=110.0),
            camera_make=None,
            camera_model="Drone <A> & B",
            focal_length_mm=24.0,
        )
        for i in range(1, 6)
    ]
    photos.append(
        make_photo("<evil>.jpg", gps=make_gps(latitude=0.0, longitude=0.0))
    )
    view.set_data(
        photos,
        severities={f"shot_{i}.jpg": Severity.AVERTISSEMENT for i in range(1, 6)},
    )
    qt_app.processEvents()

    shown_tips: list[str] = []
    hidden_calls: list[bool] = []
    monkeypatch.setattr(
        QToolTip,
        "showText",
        lambda _pos, text, *_args: shown_tips.append(text),
    )
    monkeypatch.setattr(QToolTip, "hideText", lambda: hidden_calls.append(True))

    _hover_at(view.canvas, _screen_point_of(view, "shot_1.jpg"))
    assert shown_tips
    tip = shown_tips[-1]
    assert "Position relative" in tip
    assert "WGS84" in tip
    assert "Altitude : 110.0 m" in tip
    assert "Statut : Conservée" in tip
    assert "Niveau : Avertissement" in tip
    assert "Appareil : Drone &lt;A&gt; &amp; B" in tip
    assert "<A>" not in tip
    assert "Focale : 24.0 mm" in tip
    assert "+4 autre(s) photographie(s) proche(s)" in tip
    assert "…" in tip

    # Quitter le point masque l'infobulle et réinitialise le survol
    _hover_at(view.canvas, QPoint(8, 8))
    assert hidden_calls
    assert view.canvas._hovered_path is None

    # Point aberrant centré : mention dédiée et nom échappé
    assert view.select_path("<evil>.jpg") is True
    _hover_at(view.canvas, _screen_point_of(view, "<evil>.jpg"))
    outlier_tip = shown_tips[-1]
    assert "&lt;evil&gt;.jpg" in outlier_tip
    assert "<evil>" not in outlier_tip
    assert "Point éloigné du groupe principal" in outlier_tip


# ------------------------------------------------------------------ Menu contextuel & verrous
def test_context_menu_respects_unusable_rejections_locked_and_right_click(
    make_gps_view, monkeypatch: pytest.MonkeyPatch, qt_app
) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    photos = [
        make_photo(
            "ok_dated.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3522),
            datetime_original=t0,
        ),
        make_photo(
            "ok_undated.jpg",
            gps=make_gps(latitude=48.8570, longitude=2.3522),
            datetime_original=None,
        ),
        make_photo(
            "broken.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3528),
            read_result=ReadResult.UNREADABLE,
        ),
    ]
    view.set_data(
        photos,
        statuses={
            "ok_dated.jpg": PhotoStatus.KEPT,
            "ok_undated.jpg": PhotoStatus.KEPT,
            "broken.jpg": PhotoStatus.UNUSABLE,
        },
    )
    qt_app.processEvents()

    rejections: list[tuple[list[str], bool]] = []
    shown_table: list[str] = []
    shown_gallery: list[str] = []
    shown_timeline: list[str] = []
    selected_events: list[list[str]] = []
    view.rejectionRequested.connect(lambda paths, rej: rejections.append((paths, rej)))
    view.showInTableRequested.connect(shown_table.append)
    view.showInGalleryRequested.connect(shown_gallery.append)
    view.showInTimelineRequested.connect(shown_timeline.append)
    view.selectionChanged.connect(selected_events.append)

    # 1) Sélection normale datée (non rejetée) : rejet seul + tableau + galerie + frise actifs
    view.canvas.select_paths(["ok_dated.jpg"])
    items = _open_context_menu(
        view.canvas, monkeypatch, trigger_prefix="Rejeter la sélection"
    )
    labels = dict(items)
    assert labels["Rejeter la sélection (1)"] is True
    assert "Conserver la sélection (1)" not in labels
    assert labels["Afficher dans le tableau"] is True
    assert labels["Afficher dans la galerie"] is True
    assert labels["Localiser dans la frise temporelle"] is True
    assert labels["Recentrer la carte"] is True
    label_order = [label for label, _enabled in items]
    assert label_order.index("Afficher dans le tableau") + 1 == label_order.index(
        "Afficher dans la galerie"
    )
    assert label_order.index("Afficher dans la galerie") + 1 == label_order.index(
        "Localiser dans la frise temporelle"
    )
    assert rejections == [(["ok_dated.jpg"], True)]

    _open_context_menu(
        view.canvas, monkeypatch, trigger_prefix="Afficher dans le tableau"
    )
    _open_context_menu(
        view.canvas, monkeypatch, trigger_prefix="Afficher dans la galerie"
    )
    _open_context_menu(
        view.canvas, monkeypatch, trigger_prefix="Localiser dans la frise temporelle"
    )
    assert shown_table == ["ok_dated.jpg"]
    assert shown_gallery == ["ok_dated.jpg"]
    assert shown_timeline == ["ok_dated.jpg"]

    # 2) Clic droit sur un point non sélectionné : le sélectionne et désactive la frise (non daté)
    sp_undated = _screen_point_of(view, "ok_undated.jpg")
    captured = _install_menu_spy(monkeypatch)
    QTest.mousePress(view.canvas, Qt.RightButton, Qt.NoModifier, sp_undated)
    assert view.selected_paths() == ["ok_undated.jpg"]
    assert selected_events[-1] == ["ok_undated.jpg"]
    assert dict(captured)["Localiser dans la frise temporelle"] is False

    # 3) Sélection mixte (normale non rejetée + UNUSABLE) : seule la photo modifiable est ciblée
    rejections.clear()
    view.canvas.select_paths(["ok_dated.jpg", "broken.jpg"])
    items = _open_context_menu(
        view.canvas, monkeypatch, trigger_prefix="Rejeter la sélection"
    )
    labels = dict(items)
    assert labels["Rejeter la sélection (1)"] is True
    assert "Conserver la sélection (1)" not in labels
    assert rejections == [(["ok_dated.jpg"], True)]

    # 4) Sélection uniquement UNUSABLE : verrouillé
    view.canvas.select_paths(["broken.jpg"])
    items = _open_context_menu(view.canvas, monkeypatch)
    assert items[0] == ("Non exploitable — état verrouillé", False)

    # 5) Vue Doublons verrouillée : filtrage par état conservé
    view.set_rejections_locked(True)
    view.canvas.select_paths(["ok_dated.jpg"])
    items = _open_context_menu(view.canvas, monkeypatch)
    labels = dict(items)
    assert labels["Rejet gelé dans la vue Doublons"] is False
    assert "Conserver la sélection (1)" not in labels


def test_context_menu_rejection_entries_follow_selection_state(
    make_gps_view, monkeypatch: pytest.MonkeyPatch, qt_app
) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    photos = [
        make_photo("kept.jpg", gps=make_gps(latitude=48.8566, longitude=2.3522)),
        make_photo("review.jpg", gps=make_gps(latitude=48.8568, longitude=2.3524)),
        make_photo("rej1.jpg", gps=make_gps(latitude=48.8570, longitude=2.3526)),
        make_photo("rej2.jpg", gps=make_gps(latitude=48.8572, longitude=2.3528)),
        make_photo("broken.jpg", gps=make_gps(latitude=48.8574, longitude=2.3530)),
    ]
    view.set_data(
        photos,
        statuses={
            "kept.jpg": PhotoStatus.KEPT,
            "review.jpg": PhotoStatus.TO_REVIEW,
            "rej1.jpg": PhotoStatus.REJECTED,
            "rej2.jpg": PhotoStatus.REJECTED,
            "broken.jpg": PhotoStatus.UNUSABLE,
        },
    )
    qt_app.processEvents()

    rejections: list[tuple[list[str], bool]] = []
    view.rejectionRequested.connect(lambda paths, rej: rejections.append((paths, rej)))

    def _state_actions(paths: list[str], trigger_prefix: str | None = None) -> list[str]:
        view.canvas.select_paths(paths)
        items = _open_context_menu(
            view.canvas, monkeypatch, trigger_prefix=trigger_prefix
        )
        return [
            label
            for label, _enabled in items
            if label.startswith(("Rejeter la sélection", "Conserver la sélection"))
        ]

    # Sélection unique non rejetée (KEPT / TO_REVIEW)
    assert _state_actions(["kept.jpg"]) == ["Rejeter la sélection (1)"]
    assert _state_actions(["review.jpg"]) == ["Rejeter la sélection (1)"]

    # Sélection unique rejetée
    assert _state_actions(["rej1.jpg"], trigger_prefix="Conserver la sélection") == [
        "Conserver la sélection (1)"
    ]
    assert rejections[-1] == (["rej1.jpg"], False)

    # Sélection multiple homogène non rejetée
    assert _state_actions(["kept.jpg", "review.jpg"]) == ["Rejeter la sélection (2)"]

    # Sélection multiple homogène rejetée
    assert _state_actions(["rej1.jpg", "rej2.jpg"]) == ["Conserver la sélection (2)"]

    # Sélection multiple mixte (avec UNUSABLE ignorée du compteur)
    assert _state_actions(
        ["kept.jpg", "rej1.jpg", "broken.jpg"],
        trigger_prefix="Rejeter la sélection",
    ) == [
        "Rejeter la sélection (2)",
        "Conserver la sélection (2)",
    ]
    assert rejections[-1] == (["kept.jpg", "rej1.jpg"], True)

    assert _state_actions(
        ["kept.jpg", "rej1.jpg", "broken.jpg"],
        trigger_prefix="Conserver la sélection",
    ) == [
        "Rejeter la sélection (2)",
        "Conserver la sélection (2)",
    ]
    assert rejections[-1] == (["kept.jpg", "rej1.jpg"], False)

    # Vue Doublons verrouillée : même filtrage par état (rejet remplacé par l'info gelée)
    view.set_rejections_locked(True)

    def _locked_actions(paths: list[str]) -> list[tuple[str, bool]]:
        view.canvas.select_paths(paths)
        items = _open_context_menu(view.canvas, monkeypatch)
        return [
            (label, enabled)
            for label, enabled in items
            if label == "Rejet gelé dans la vue Doublons"
            or label.startswith(("Rejeter la sélection", "Conserver la sélection"))
        ]

    assert _locked_actions(["kept.jpg"]) == [("Rejet gelé dans la vue Doublons", False)]
    assert _locked_actions(["rej1.jpg"]) == [("Conserver la sélection (1)", True)]
    assert _locked_actions(["kept.jpg", "rej1.jpg", "broken.jpg"]) == [
        ("Rejet gelé dans la vue Doublons", False),
        ("Conserver la sélection (2)", True),
    ]


# ------------------------------------------------------------------ select_path & Export PNG
def test_set_selected_paths_is_silent_and_filters_unprojectable(
    make_gps_view, qt_app
) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    photos = [
        make_photo("a.jpg", gps=make_gps(latitude=48.8566, longitude=2.3522)),
        make_photo("b.jpg", gps=make_gps(latitude=48.8580, longitude=2.3540)),
        make_photo("no_gps.jpg", gps=None),
    ]
    emitted: list[list[str]] = []
    view.selectionChanged.connect(emitted.append)
    view.set_data(
        photos,
        statuses={"a.jpg": PhotoStatus.KEPT, "b.jpg": PhotoStatus.REJECTED},
    )
    qt_app.processEvents()
    center = (
        view.canvas._center_east_m,
        view.canvas._center_north_m,
    )
    scale = view.canvas._px_per_m

    view.set_selected_paths(["a.jpg", "no_gps.jpg", "absent.jpg"])
    assert view.selected_paths() == ["a.jpg"]
    assert emitted == []
    assert (
        view.canvas._center_east_m,
        view.canvas._center_north_m,
    ) == pytest.approx(center)
    assert view.canvas._px_per_m == pytest.approx(scale)

    view.set_selected_paths(())
    assert view.selected_paths() == []
    assert emitted == []


def test_select_path_centers_emits_and_unhides_rejected(make_gps_view, qt_app) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    photos = [
        make_photo("a.jpg", gps=make_gps(latitude=48.8566, longitude=2.3522)),
        make_photo("b.jpg", gps=make_gps(latitude=48.8580, longitude=2.3540)),
        make_photo("no_gps.jpg", gps=None),
    ]
    emitted: list[list[str]] = []
    view.selectionChanged.connect(emitted.append)
    view.set_data(
        photos,
        statuses={"a.jpg": PhotoStatus.KEPT, "b.jpg": PhotoStatus.REJECTED},
    )
    view.hide_rejected_checkbox.setChecked(True)
    qt_app.processEvents()

    assert view.select_path("absent.jpg") is False
    assert view.select_path("no_gps.jpg") is False
    assert emitted == []

    assert view.select_path("b.jpg") is True
    pt_b = view._projection.points_by_path["b.jpg"]
    assert not view.hide_rejected_checkbox.isChecked()
    assert view.selected_paths() == ["b.jpg"]
    assert emitted == [["b.jpg"]]
    assert view.canvas._needs_fit is False
    assert view.canvas._center_east_m == pytest.approx(pt_b.east_m)
    assert view.canvas._center_north_m == pytest.approx(pt_b.north_m)


def test_select_path_before_first_show_fits_scale_and_keeps_center(
    make_gps_view, qt_app
) -> None:
    view = make_gps_view()
    view.resize(640, 480)
    # Vue encore cachée : la projection est chargée avant le premier cadrage.
    photos = [
        make_photo("a.jpg", gps=make_gps(latitude=48.8566, longitude=2.3522)),
        make_photo("b.jpg", gps=make_gps(latitude=48.8766, longitude=2.3822)),
    ]
    view.set_data(photos)
    assert view.canvas._needs_fit is True

    assert view.select_path("b.jpg") is True
    pt_b = view._projection.points_by_path["b.jpg"]
    assert view.canvas._needs_fit is False
    assert view.canvas._pending_center_path == "b.jpg"
    assert view.canvas._center_east_m == pytest.approx(pt_b.east_m)
    assert view.canvas._center_north_m == pytest.approx(pt_b.north_m)

    view.show()
    qt_app.processEvents()
    view.canvas.repaint()
    qt_app.processEvents()

    assert view.canvas._pending_center_path is None
    assert view.canvas._px_per_m < 1.0
    assert view.canvas._center_east_m == pytest.approx(pt_b.east_m)
    assert view.canvas._center_north_m == pytest.approx(pt_b.north_m)
    sp_b = view.canvas._world_to_screen(pt_b.east_m, pt_b.north_m)
    assert sp_b.x() == pytest.approx(view.canvas.width() * 0.5)
    assert sp_b.y() == pytest.approx(view.canvas.height() * 0.5)

    # Une fois cadrée, un nouvel appel à select_path conserve le zoom courant.
    view.canvas._px_per_m = 2.5
    assert view.select_path("a.jpg") is True
    pt_a = view._projection.points_by_path["a.jpg"]
    assert view.canvas._pending_center_path is None
    assert view.canvas._px_per_m == pytest.approx(2.5)
    assert view.canvas._center_east_m == pytest.approx(pt_a.east_m)
    assert view.canvas._center_north_m == pytest.approx(pt_a.north_m)


def test_export_png_default_path_cancel_success_and_error(
    make_gps_view,
    modal_dialogs,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    qt_app,
) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    view.set_data(
        [make_photo("a.jpg", gps=make_gps(latitude=48.8566, longitude=2.3522))],
        source_path=None,
    )

    messages: list[str] = []
    view.statusMessage.connect(messages.append)

    # Chemin par défaut sans source_path
    seen_defaults: list[str] = []

    def fake_save_dialog(_p, _t, default_dir, _f):
        seen_defaults.append(default_dir)
        return ("", "")

    monkeypatch.setattr(QFileDialog, "getSaveFileName", fake_save_dialog)
    view.export_png()
    assert seen_defaults == ["carte_gps.png"]
    assert messages == []

    # Avec source_path : chemin par défaut = <source>/carte_gps.png
    view.set_source_path(tmp_path)
    seen_defaults.clear()
    view.export_png()
    assert seen_defaults == [str(tmp_path / "carte_gps.png")]
    assert messages == []

    # Succès
    out_file = tmp_path / "carte_test.png"
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        lambda *_args: (str(out_file), "Images PNG (*.png)"),
    )
    view.export_png()
    assert out_file.is_file()
    with Image.open(out_file) as img:
        assert img.format == "PNG"
        assert img.width >= 1600  # 2× DPR
    assert len(messages) == 1
    assert str(out_file) in messages[0]

    # Échec d'enregistrement (dossier parent inexistant)
    bad_file = tmp_path / "dossier_inexistant" / "carte.png"
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        lambda *_args: (str(bad_file), "Images PNG (*.png)"),
    )
    view.export_png()
    assert any(kind == "QMessageBox.warning" for kind, *_ in modal_dialogs.recorded)


# ------------------------------------------------------------------ Intégration ResultsPanel
def test_results_panel_integration_filtering_duplicates_navigation_and_selection(
    make_main_window, fake_exiftool_client, monkeypatch: pytest.MonkeyPatch, qt_app
) -> None:
    window = make_main_window(exiftool_client=fake_exiftool_client)
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    photos = [
        make_photo(
            "a.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3522, altitude_m=100.0),
            datetime_original=t0,
        ),
        make_photo(
            "dup.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3522, altitude_m=100.0),
            datetime_original=t0,
        ),
        make_photo(
            "b.jpg",
            gps=make_gps(latitude=48.8576, longitude=2.3532, altitude_m=120.0),
            datetime_original=t0 + timedelta(seconds=10),
        ),
        make_photo(
            "undated.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3532, altitude_m=110.0),
            datetime_original=None,
        ),
    ]
    report = make_report(
        photos=photos,
        findings=[
            make_finding(
                rule_id="duplicate_exact",
                severity=Severity.AVERTISSEMENT,
                affected=["a.jpg", "dup.jpg"],
                scope=Scope.DATASET,
            )
        ],
        source_path=Path("chantier_drone"),
    )
    dup_plan = make_duplicate_plan([make_duplicate_group_plan("a.jpg", ["dup.jpg"])])
    visible_photos = (photos[0], photos[2], photos[3])

    window.session.report = report
    window.session.store = DecisionStore(report)
    window.session.photos_by_path = {p.relative_path: p for p in report.photos}
    window.session.duplicates = dup_plan

    panel = window.results_panel
    panel.begin_report(report)
    panel.apply_duplicate_plan(dup_plan)
    panel.finish_report(report, visible_photos)
    panel.gps_view_button.click()
    window.show()
    qt_app.processEvents()

    assert panel.view_stack.currentWidget() is panel.gps_map
    assert panel.gps_view_button.isChecked()
    assert not panel.profile_view_button.isChecked()
    assert panel.gps_map.dataset_label.text() == "chantier_drone"
    # La copie de doublon masquée dans proxy ne doit pas apparaître sur la carte
    assert set(panel.gps_map._projection.points_by_path.keys()) == {
        "a.jpg",
        "b.jpg",
        "undated.jpg",
    }

    base_origin = panel.gps_map._base_projection.origin
    assert base_origin is not None

    # Sélection sur la carte → propagation vers Tableau, Galerie et fiche Détail
    sp_b = _screen_point_of(panel.gps_map, "b.jpg")
    QTest.mouseClick(panel.gps_map.canvas, Qt.LeftButton, Qt.NoModifier, sp_b)
    qt_app.processEvents()
    assert "b.jpg" in panel.detail_label.text()
    file_column = column_position(panel.model, "file")
    selected_rows = panel.table.selectionModel().selectedRows(file_column)
    assert [idx.data() for idx in selected_rows] == ["b.jpg"]
    gallery_indexes = panel.gallery.selectionModel().selectedIndexes()
    assert [
        idx.sibling(idx.row(), file_column).data() for idx in gallery_indexes
    ] == ["b.jpg"]

    # Rejet depuis le menu contextuel : synchro store/modèle/carte sans recalcul ENU ni recadrage
    saved_scale = panel.gps_map.canvas._px_per_m
    saved_center = (
        panel.gps_map.canvas._center_east_m,
        panel.gps_map.canvas._center_north_m,
    )
    filter_calls: list[object] = []
    orig_filter_projection = gps_map_mod.filter_projection

    def tracked_filter_projection(*args, **kwargs):
        filter_calls.append(args)
        return orig_filter_projection(*args, **kwargs)

    monkeypatch.setattr(gps_map_mod, "filter_projection", tracked_filter_projection)
    _open_context_menu(
        panel.gps_map.canvas, monkeypatch, trigger_prefix="Rejeter la sélection"
    )
    qt_app.processEvents()
    assert filter_calls == []
    assert window.session.store.status_of("b.jpg") == PhotoStatus.REJECTED
    assert panel.gps_map._statuses["b.jpg"] == PhotoStatus.REJECTED
    assert panel.gps_map.canvas._nodes_by_path["b.jpg"].status == PhotoStatus.REJECTED
    assert panel.gps_map.canvas._px_per_m == pytest.approx(saved_scale)
    assert (
        panel.gps_map.canvas._center_east_m,
        panel.gps_map.canvas._center_north_m,
    ) == pytest.approx(saved_center)

    # Relais de navigation croisée et barre d'état
    panel.gps_map.showInTableRequested.emit("b.jpg")
    assert panel.view_stack.currentWidget() is panel.table
    assert [
        idx.data()
        for idx in panel.table.selectionModel().selectedRows(file_column)
    ] == ["b.jpg"]

    panel.gps_map.showInGalleryRequested.emit("b.jpg")
    assert panel.view_stack.currentWidget() is panel.gallery
    assert panel.gallery.selected_paths() == ["b.jpg"]

    panel.gps_map.showInTimelineRequested.emit("b.jpg")
    assert panel.view_stack.currentWidget() is panel.timeline
    assert panel.timeline.selected_paths() == ["b.jpg"]

    panel.gps_view_button.click()
    panel.gps_map.showInTimelineRequested.emit("undated.jpg")
    assert panel.view_stack.currentWidget() is panel.gps_map

    panel.gps_map.statusMessage.emit("Carte GPS exportée : demo.png")
    assert window.status_message_label.text() == "Carte GPS exportée : demo.png"

    # Filtrage texte : origine, zoom et centre fixes, purge de la sélection/survol masqués
    filter_scale = panel.gps_map.canvas._px_per_m
    filter_center = (
        panel.gps_map.canvas._center_east_m,
        panel.gps_map.canvas._center_north_m,
    )
    panel.gps_map.canvas.select_paths(["b.jpg"])
    panel.gps_map.canvas._hovered_path = "b.jpg"
    panel.filter_bar.search.setText("a.jpg")
    qt_app.processEvents()
    assert set(panel.gps_map._projection.points_by_path.keys()) == {"a.jpg"}
    assert panel.gps_map._projection.origin == base_origin
    assert panel.gps_map.canvas._px_per_m == pytest.approx(filter_scale)
    assert (
        panel.gps_map.canvas._center_east_m,
        panel.gps_map.canvas._center_north_m,
    ) == pytest.approx(filter_center)
    assert panel.gps_map.selected_paths() == []
    assert panel.gps_map.canvas._hovered_path is None
    panel.filter_bar.search.clear()
    qt_app.processEvents()

    # Filtre Règle = duplicate_exact → verrouillage du rejet sur la carte GPS
    dup_idx = panel.filter_bar.rule.findData("duplicate_exact")
    assert dup_idx >= 0
    panel.filter_bar.rule.setCurrentIndex(dup_idx)
    qt_app.processEvents()
    assert panel.proxy.rejections_locked is True
    panel.gps_map.canvas.select_paths(["a.jpg"])
    items = _open_context_menu(panel.gps_map.canvas, monkeypatch)
    assert dict(items)["Rejet gelé dans la vue Doublons"] is False

    # Réinitialisation complète
    panel.reset()
    assert panel.gps_map._projection.plotted_count == 0
    assert panel.gps_map.selected_paths() == []
    assert panel.gps_map.dataset_label.text() == ""
    assert not panel.gps_map.include_outliers_checkbox.isEnabled()
    assert not panel.gps_map.include_outliers_checkbox.isChecked()


def test_gps_map_opens_centered_and_fitted_on_first_display(
    make_main_window, fake_exiftool_client, qt_app
) -> None:
    window = make_main_window(exiftool_client=fake_exiftool_client)
    photos = [
        make_photo("a.jpg", gps=make_gps(latitude=48.8566, longitude=2.3522)),
        make_photo("b.jpg", gps=make_gps(latitude=48.8576, longitude=2.3532)),
    ]
    report = make_report(photos=photos, source_path=Path("site_vol"))

    window.session.report = report
    window.session.store = DecisionStore(report)
    window.session.photos_by_path = {p.relative_path: p for p in report.photos}
    window.resize(1280, 800)
    window.show()
    window.space_stack.setCurrentIndex(1)  # Espace Explorer & Trier
    qt_app.processEvents()

    panel = window.results_panel
    canvas = panel.gps_map.canvas
    panel.begin_report(report)
    panel.finish_report(report, tuple(photos))
    qt_app.processEvents()

    assert panel.view_stack.currentWidget() is panel.table
    assert canvas.isVisible() is False
    assert canvas._needs_fit is True

    # Un filtre vide puis effacé avant la première ouverture conserve le cadrage différé
    panel.filter_bar.search.setText("introuvable")
    qt_app.processEvents()
    assert panel.gps_map._projection.plotted_count == 0
    assert canvas._needs_fit is True
    panel.filter_bar.search.clear()
    qt_app.processEvents()
    assert panel.gps_map._projection.plotted_count == 2
    assert canvas._needs_fit is True

    # Première ouverture de l'onglet Carte GPS : cadrage automatique à la taille réelle
    panel.gps_view_button.click()
    qt_app.processEvents()
    assert canvas.isVisible() is True
    assert canvas.width() > 100
    assert canvas._needs_fit is False

    fitted_scale = canvas._px_per_m
    fitted_center = (canvas._center_east_m, canvas._center_north_m)
    panel.gps_map.fit_view()
    assert canvas._px_per_m == pytest.approx(fitted_scale)
    assert (canvas._center_east_m, canvas._center_north_m) == pytest.approx(
        fitted_center
    )

    # Un cadrage personnalisé est conservé en quittant puis en rouvrant la vue
    canvas._px_per_m = fitted_scale * 2.0
    canvas._center_east_m += 10.0
    canvas._center_north_m -= 5.0
    saved_view = (canvas._px_per_m, canvas._center_east_m, canvas._center_north_m)
    panel.table_view_button.click()
    qt_app.processEvents()
    panel.gps_view_button.click()
    qt_app.processEvents()
    assert (canvas._px_per_m, canvas._center_east_m, canvas._center_north_m) == (
        pytest.approx(saved_view[0]),
        pytest.approx(saved_view[1]),
        pytest.approx(saved_view[2]),
    )


def test_checkbox_row_order_and_spacing(make_gps_view) -> None:
    view = make_gps_view()
    root = view.layout()
    assert root is not None
    checkbox_layout = None
    for index in range(root.count()):
        candidate = root.itemAt(index).layout()
        if candidate is not None and candidate.indexOf(view.track_checkbox) >= 0:
            checkbox_layout = candidate
            break
    assert checkbox_layout is not None
    assert checkbox_layout.spacing() == 16
    assert [checkbox_layout.itemAt(i).widget() for i in range(4)] == [
        view.track_checkbox,
        view.grid_checkbox,
        view.hide_rejected_checkbox,
        view.include_outliers_checkbox,
    ]


# ------------------------------------------------------------------ Sessions
def _session_texts(view: PhotoGpsMapView) -> list[str]:
    combo = view.session_combo
    return [combo.itemText(i) for i in range(combo.count())]


def test_session_combo_default_disabled_and_enabled_outside_session(
    make_gps_view,
) -> None:
    view = make_gps_view()
    assert view.session_combo.currentText() == "Session : Toutes"
    assert view.session_combo.currentData() == -1
    assert not view.session_combo.isEnabled()
    assert "Aucune segmentation" in view.session_combo.toolTip()

    t0 = datetime(2026, 6, 1, 10, 0, 0)
    dated = [
        make_photo(
            "a.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3522),
            datetime_original=t0,
        ),
        make_photo(
            "b.jpg",
            gps=make_gps(latitude=48.8567, longitude=2.3523),
            datetime_original=t0 + timedelta(seconds=10),
        ),
    ]
    # Une seule session et aucun point hors session : le sélecteur reste inactif.
    view.set_data(dated)
    assert _session_texts(view) == ["Session : Toutes", "Session : 1 (2)"]
    assert not view.session_combo.isEnabled()
    assert view.session_combo.currentData() == -1

    # Une photo sans date hors session rend l'isolement utile.
    undated = make_photo(
        "undated.jpg",
        gps=make_gps(latitude=48.8568, longitude=2.3524),
        datetime_original=None,
    )
    view.set_data([*dated, undated])
    assert view.session_combo.isEnabled()
    assert _session_texts(view) == ["Session : Toutes", "Session : 1 (2)"]
    assert "Aucune segmentation" not in view.session_combo.toolTip()

    view.set_selected_paths(["a.jpg"])
    view.clear()
    assert _session_texts(view) == ["Session : Toutes"]
    assert not view.session_combo.isEnabled()
    assert view._last_external_selection is None


def test_session_selector_isolates_session_updates_footer_outliers_and_view(
    make_gps_view, qt_app
) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    photos = [
        make_photo(
            "s1_a.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3522, altitude_m=100.0),
            datetime_original=t0,
        ),
        make_photo(
            "s1_b.jpg",
            gps=make_gps(latitude=48.8568, longitude=2.3524, altitude_m=102.0),
            datetime_original=t0 + timedelta(seconds=20),
        ),
        make_photo(
            "s1_glitch.jpg",
            gps=make_gps(latitude=0.0, longitude=0.0, altitude_m=0.0),
            datetime_original=t0 + timedelta(seconds=40),
        ),
        make_photo(
            "s2_a.jpg",
            gps=make_gps(latitude=48.8580, longitude=2.3560, altitude_m=120.0),
            datetime_original=t0 + timedelta(hours=2),
        ),
        make_photo(
            "s2_b.jpg",
            gps=make_gps(latitude=48.8582, longitude=2.3562, altitude_m=124.0),
            datetime_original=t0 + timedelta(hours=2, seconds=20),
        ),
    ]
    view.set_data(photos)
    qt_app.processEvents()

    assert view.session_combo.isEnabled()
    assert _session_texts(view) == [
        "Session : Toutes",
        "Session : 1 (3)",
        "Session : 2 (2)",
    ]
    all_footer = view.stats_label.text()
    assert all_footer.startswith("5 / 5 photos GPS")
    assert "1 point(s) éloigné(s)" in all_footer
    assert not all_footer.startswith("Session")
    assert view.include_outliers_checkbox.isEnabled()

    index_s2 = view.session_combo.findData(1)
    assert index_s2 == 2
    assert "2 photographie(s) géolocalisée(s)" in view.session_combo.itemData(
        index_s2, Qt.ToolTipRole
    )
    view.session_combo.setCurrentIndex(index_s2)
    qt_app.processEvents()

    assert view._selected_session == 1
    assert set(view._projection.points_by_path) == {"s2_a.jpg", "s2_b.jpg"}
    assert set(view.canvas._nodes_by_path) == {"s2_a.jpg", "s2_b.jpg"}
    footer = view.stats_label.text()
    assert footer.startswith("Session 2 · 2 / 2 photos GPS")
    assert "alt. 120.0–124.0\u00a0m" in footer
    assert not view.include_outliers_checkbox.isEnabled()
    assert not view.include_outliers_checkbox.isChecked()
    assert view.canvas._center_east_m == pytest.approx(
        0.5 * (view._projection.cluster_min_east_m + view._projection.cluster_max_east_m)
    )
    assert view.canvas._center_north_m == pytest.approx(
        0.5
        * (view._projection.cluster_min_north_m + view._projection.cluster_max_north_m)
    )

    view.session_combo.setCurrentIndex(view.session_combo.findData(0))
    qt_app.processEvents()
    assert view._selected_session == 0
    assert view.include_outliers_checkbox.isEnabled()
    footer = view.stats_label.text()
    assert footer.startswith("Session 1 · 3 / 3 photos GPS")
    assert "1 point(s) éloigné(s)" in footer

    view.session_combo.setCurrentIndex(0)
    qt_app.processEvents()
    assert view._selected_session is None
    assert view.stats_label.text().startswith("5 / 5 photos GPS")
    assert set(view._projection.points_by_path) == {p.relative_path for p in photos}


def test_session_selector_mixed_bases_and_suspicious_dates(make_gps_view) -> None:
    view = make_gps_view()
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    aware_tz = timezone(timedelta(hours=2))
    naive_photos = [
        make_photo(
            "n1.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3522),
            datetime_original=t0,
        ),
        make_photo(
            "n2.jpg",
            gps=make_gps(latitude=48.8567, longitude=2.3523),
            datetime_original=t0 + timedelta(seconds=10),
        ),
    ]
    aware_photos = [
        make_photo(
            "a1.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3522),
            datetime_original=t0.replace(tzinfo=aware_tz),
        ),
        make_photo(
            "a2.jpg",
            gps=make_gps(latitude=48.8567, longitude=2.3523),
            datetime_original=(t0 + timedelta(seconds=10)).replace(tzinfo=aware_tz),
        ),
    ]
    view.set_data([*naive_photos, *aware_photos])
    assert _session_texts(view) == [
        "Session : Toutes",
        "Session : 1 · sans (2)",
        "Session : 2 · avec (2)",
    ]
    view.session_combo.setCurrentIndex(view.session_combo.findData(1))
    assert view.stats_label.text().startswith(
        "Session 2 (avec fuseau) · 2 / 2 photos GPS"
    )
    assert "(avec fuseau, heure UTC)" in view.session_combo.itemData(
        view.session_combo.currentIndex(), Qt.ToolTipRole
    )
    view.session_combo.setCurrentIndex(view.session_combo.findData(0))
    assert view.stats_label.text().startswith(
        "Session 1 (sans fuseau) · 2 / 2 photos GPS"
    )

    # Une date suspecte de l'autre base n'est pas une session : le jeu reste
    # homogène (seules les sessions valides comptent pour les libellés).
    suspicious = make_photo(
        "suspicious.jpg",
        gps=make_gps(latitude=48.8569, longitude=2.3525),
        datetime_original=datetime(1999, 5, 1, 9, 0, tzinfo=aware_tz),
    )
    view.set_data([*naive_photos, suspicious])
    assert not view._base_sessions_mixed
    assert _session_texts(view) == ["Session : Toutes", "Session : 1 (2)"]
    assert view.session_combo.isEnabled()
    view.session_combo.setCurrentIndex(view.session_combo.findData(0))
    assert view.stats_label.text().startswith("Session 1 · 2 / 2 photos GPS")
    assert "fuseau" not in view.stats_label.text()


def test_compact_popup_width_fits_longest_item_without_extra_chrome(
    make_gps_view, qt_app
) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    view.set_data(
        [
            make_photo(
                f"p{i}.jpg",
                gps=make_gps(latitude=48.8566 + i * 0.0001, longitude=2.3522),
                datetime_original=t0 + timedelta(days=i),
            )
            for i in range(3)
        ]
    )
    qt_app.processEvents()

    for combo in (view.color_combo, view.session_combo, view.label_combo):
        combo.showPopup()
        qt_app.processEvents()
        try:
            container = combo.view().window()
            metrics = QFontMetrics(combo.font())
            widest = max(
                metrics.horizontalAdvance(combo.itemText(i))
                for i in range(combo.count())
            )
            expected = widest + gps_map_mod._COMBO_POPUP_MARGIN
            assert container.width() == pytest.approx(expected, abs=1.0)
            # Le champ fermé a la même largeur que la popup (place de la flèche
            # et marges du champ retirées), comme les listes de la Frise.
            assert combo.sizeHint().width() == pytest.approx(expected, abs=1.0)
            assert combo.minimumSizeHint().width() == pytest.approx(
                expected, abs=1.0
            )
        finally:
            combo.hidePopup()
            qt_app.processEvents()


def test_compact_popup_rows_share_same_text_indent(make_gps_view, qt_app) -> None:
    view = make_gps_view()
    view.setStyleSheet(APP_STYLESHEET)
    view.show()
    qt_app.processEvents()
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    view.set_data(
        [
            make_photo(
                f"p{day}.jpg",
                gps=make_gps(latitude=48.8566 + day * 0.0001, longitude=2.3522),
                datetime_original=t0 + timedelta(days=day),
            )
            for day in (0, 1, 2, 10, 11)
        ]
    )
    qt_app.processEvents()
    combo = view.session_combo
    assert combo.count() == 3
    for compact in (view.color_combo, combo, view.label_combo):
        assert isinstance(
            compact.view().itemDelegate(), gps_map_mod._CompactPopupItemDelegate
        )

    combo.showPopup()
    qt_app.processEvents()
    try:
        popup_view = combo.view()
        image = popup_view.viewport().grab().toImage()
        starts: list[int] = []
        for row in range(combo.count()):
            rect = popup_view.visualRect(combo.model().index(row, 0))
            start = None
            for x in range(rect.left(), min(image.width(), rect.right() + 1)):
                for y in range(max(0, rect.top() + 2), min(image.height(), rect.bottom())):
                    color = image.pixelColor(x, y)
                    if (
                        min(color.red(), color.green(), color.blue()) > 180
                        and max(color.red(), color.green(), color.blue())
                        - min(color.red(), color.green(), color.blue())
                        < 30
                    ):
                        start = x
                        break
                if start is not None:
                    break
            assert start is not None
            starts.append(start)
        # Ligne sélectionnée (« Session : Toutes ») et autres lignes : même retrait.
        assert len(set(starts)) == 1

        # Popup rectangulaire : coins nets sur la bordure (pas de coins arrondis
        # hérités de QListView) et lignes de largeur identique.
        widths = {
            popup_view.visualRect(combo.model().index(row, 0)).width()
            for row in range(combo.count())
        }
        assert len(widths) == 1
        view_image = popup_view.grab().toImage()
        border = QColor("#2a2e38")
        width = view_image.width()
        height = view_image.height()
        assert view_image.pixelColor(0, 0) == border
        assert view_image.pixelColor(width - 1, 0) == border
        assert view_image.pixelColor(0, height - 1) == border
        assert view_image.pixelColor(width - 1, height - 1) == border
    finally:
        combo.hidePopup()
        qt_app.processEvents()


# ------------------------------------------------------------------ Étiquettes
def test_label_combo_defaults_to_none_and_ordre_rules(make_gps_view, qt_app) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    assert view.label_combo.currentText() == "Étiquettes : Aucune"
    assert view.label_combo.currentData() == "Aucune"
    assert [
        view.label_combo.itemText(i) for i in range(view.label_combo.count())
    ] == ["Étiquettes : Aucune", "Ordre", "Fichier", "Altitude", "Heure"]

    t0 = datetime(2026, 6, 1, 10, 0, 0)
    photos = [
        make_photo(
            "z_first.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3522),
            datetime_original=t0,
        ),
        make_photo(
            "a_second.jpg",
            gps=make_gps(latitude=48.8567, longitude=2.3523),
            datetime_original=t0 + timedelta(seconds=1),
            subsec="900",
        ),
        make_photo(
            "m_subsec.jpg",
            gps=make_gps(latitude=48.8568, longitude=2.3524),
            datetime_original=t0 + timedelta(seconds=1),
            subsec="100",
        ),
        make_photo(
            "undated.jpg",
            gps=make_gps(latitude=48.8569, longitude=2.3525),
            datetime_original=None,
        ),
        make_photo(
            "suspicious.jpg",
            gps=make_gps(latitude=48.8570, longitude=2.3526),
            datetime_original=datetime(2000, 1, 1, 8, 0, 0),
        ),
    ]
    view.set_data(photos)
    qt_app.processEvents()

    # Défaut « Aucune » : aucune étiquette dessinée.
    view.grab()
    assert view.canvas._label_mode == "Aucune"
    assert view.canvas._placed_labels == {}

    view.label_combo.setCurrentIndex(view.label_combo.findData("Ordre"))
    qt_app.processEvents()
    labels = {
        path: node.label for path, node in view.canvas._nodes_by_path.items()
    }
    assert labels == {
        "z_first.jpg": "1",
        "m_subsec.jpg": "2",
        "a_second.jpg": "3",
        "undated.jpg": "",
        "suspicious.jpg": "",
    }
    # Les dates suspectes et les sans-date n'apparaissent ni dans le pied ni dans l'ordre.
    assert "ordre masqué" not in view.stats_label.text()

    # Une session d'une seule photo datée affiche bien « 1 » (singleton inclus).
    view.set_data(
        [make_photo("solo.jpg", gps=make_gps(), datetime_original=t0)]
    )
    assert view.canvas._nodes_by_path["solo.jpg"].label == "1"

    # Scène mêlant les deux bases : ordre masqué avec mention explicite.
    aware_tz = timezone(timedelta(hours=2))
    mixed = [
        make_photo(
            "naive.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3522),
            datetime_original=t0,
        ),
        make_photo(
            "aware.jpg",
            gps=make_gps(latitude=48.8567, longitude=2.3523),
            datetime_original=t0.replace(tzinfo=aware_tz),
        ),
    ]
    view.set_data(mixed)
    assert [n.label for n in view.canvas._nodes_by_path.values()] == ["", ""]
    assert "ordre masqué (fuseaux mixtes)" in view.stats_label.text()
    view.grab()
    assert view.canvas._placed_labels == {}

    # Isoler une session rétablit la numérotation et retire la mention.
    view.session_combo.setCurrentIndex(view.session_combo.findData(1))
    assert view.canvas._nodes_by_path["aware.jpg"].label == "1"
    assert "ordre masqué" not in view.stats_label.text()
    view.session_combo.setCurrentIndex(view.session_combo.findData(0))
    assert view.canvas._nodes_by_path["naive.jpg"].label == "1"


def test_label_modes_file_altitude_and_time_formatting(
    make_gps_view, qt_app
) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    t0 = datetime(2026, 6, 1, 10, 5, 7)
    aware_tz = timezone(timedelta(hours=2))
    photos = [
        make_photo(
            "<evil>&.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3522, altitude_m=110.5),
            datetime_original=t0,
        ),
        make_photo(
            "neg_zero.jpg",
            gps=make_gps(latitude=48.8567, longitude=2.3523, altitude_m=-0.04),
            datetime_original=datetime(2026, 6, 1, 12, 5, 7, tzinfo=aware_tz),
        ),
        make_photo(
            "no_alt.jpg",
            gps=make_gps(latitude=48.8568, longitude=2.3524, altitude_m=None),
            datetime_original=None,
        ),
    ]
    view.set_data(photos)

    view.label_combo.setCurrentIndex(view.label_combo.findData("Fichier"))
    nodes = view.canvas._nodes_by_path
    assert nodes["<evil>&.jpg"].label == "<evil>&.jpg"
    assert nodes["neg_zero.jpg"].label == "neg_zero.jpg"
    assert nodes["no_alt.jpg"].label == "no_alt.jpg"

    view.label_combo.setCurrentIndex(view.label_combo.findData("Altitude"))
    nodes = view.canvas._nodes_by_path
    assert nodes["<evil>&.jpg"].label == "110,5\u00a0m"
    assert nodes["neg_zero.jpg"].label == "0,0\u00a0m"
    assert nodes["no_alt.jpg"].label == ""

    view.label_combo.setCurrentIndex(view.label_combo.findData("Heure"))
    nodes = view.canvas._nodes_by_path
    assert nodes["<evil>&.jpg"].label == "10:05:07"
    assert nodes["neg_zero.jpg"].label == "10:05:07\u00a0UTC"
    assert nodes["no_alt.jpg"].label == ""

    # Nom long : élision en pixels dans la scène, texte brut sans HTML.
    long_name = "un_nom_de_fichier_vraiment_tres_long_pour_tester_l_elision.jpg"
    view.set_data(
        [
            make_photo(
                long_name,
                gps=make_gps(latitude=48.8566, longitude=2.3522),
            ),
            make_photo(
                "<evil>&.jpg",
                gps=make_gps(latitude=48.8576, longitude=2.3536),
            ),
        ]
    )
    view.label_combo.setCurrentIndex(view.label_combo.findData("Fichier"))
    qt_app.processEvents()
    view.grab()
    assert view.canvas._nodes_by_path[long_name].label == long_name
    placed = view.canvas._placed_labels
    assert long_name in placed
    max_label_width = (
        gps_map_mod._LABEL_MAX_WIDTH_PX + 2 * gps_map_mod._LABEL_PADDING_H
    )
    assert placed[long_name].width() <= max_label_width + 1.0
    assert "<evil>&.jpg" in placed


def test_labels_anti_overlap_priority_hover_selection_and_hidden_rejected(
    make_gps_view, monkeypatch: pytest.MonkeyPatch, qt_app
) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    colocated = make_gps(latitude=48.8566, longitude=2.3522)
    photos = [
        make_photo("a.jpg", gps=colocated),
        make_photo("b.jpg", gps=colocated),
    ]
    view.set_data(
        photos,
        statuses={"a.jpg": PhotoStatus.REJECTED, "b.jpg": PhotoStatus.KEPT},
    )
    view.label_combo.setCurrentIndex(view.label_combo.findData("Fichier"))
    qt_app.processEvents()

    # Points colocalisés : une seule étiquette, premier chemin par ordre stable.
    view.grab()
    assert list(view.canvas._placed_labels) == ["a.jpg"]

    # Masquer les rejetées libère la place pour le voisin.
    view.hide_rejected_checkbox.setChecked(True)
    qt_app.processEvents()
    view.grab()
    assert list(view.canvas._placed_labels) == ["b.jpg"]
    view.hide_rejected_checkbox.setChecked(False)
    qt_app.processEvents()

    # La sélection passe avant les autres points.
    view.canvas.select_paths(["b.jpg"])
    view.grab()
    assert list(view.canvas._placed_labels) == ["b.jpg"]
    view.canvas.select_paths(["a.jpg"])
    view.grab()
    assert list(view.canvas._placed_labels) == ["a.jpg"]

    # Le survol passe avant la sélection : deux étiquettes voisines en conflit.
    close_photos = [
        make_photo("h1.jpg", gps=make_gps(latitude=48.8566, longitude=2.3522)),
        make_photo("h2.jpg", gps=make_gps(latitude=48.8566, longitude=2.35235)),
    ]
    view.set_data(close_photos)
    canvas = view.canvas
    pt_h1 = view._projection.points_by_path["h1.jpg"]
    pt_h2 = view._projection.points_by_path["h2.jpg"]
    canvas._px_per_m = 1.0
    canvas._center_east_m = 0.5 * (pt_h1.east_m + pt_h2.east_m)
    canvas._center_north_m = pt_h1.north_m
    canvas._needs_fit = False
    view.grab()
    assert list(canvas._placed_labels) == ["h1.jpg"]

    canvas.select_paths(["h1.jpg"])
    view.grab()
    assert list(canvas._placed_labels) == ["h1.jpg"]

    monkeypatch.setattr(QToolTip, "showText", lambda *_args: None)
    monkeypatch.setattr(QToolTip, "hideText", lambda: None)
    _hover_at(canvas, _screen_point_of(view, "h2.jpg"))
    assert canvas._hovered_path == "h2.jpg"
    view.grab()
    assert list(canvas._placed_labels) == ["h2.jpg"]


def test_labels_avoid_scale_bar_north_arrow_and_mirror_near_right_edge(
    make_gps_view, qt_app
) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    view.set_data(
        [make_photo("a.jpg", gps=make_gps(latitude=48.8566, longitude=2.3522))]
    )
    view.label_combo.setCurrentIndex(view.label_combo.findData("Fichier"))
    qt_app.processEvents()
    canvas = view.canvas
    pt = view._projection.points_by_path["a.jpg"]

    def _place_point_at(sx: float, sy: float) -> None:
        scale = canvas._px_per_m
        canvas._center_east_m = pt.east_m - (sx - canvas.width() / 2.0) / scale
        canvas._center_north_m = pt.north_m + (sy - canvas.height() / 2.0) / scale
        canvas._needs_fit = False
        canvas._pending_center_path = None
        canvas.update()
        qt_app.processEvents()
        view.grab()

    # Au centre : étiquette ancrée à droite du point.
    _place_point_at(canvas.width() / 2.0, canvas.height() / 2.0)
    assert canvas._placed_labels["a.jpg"].left() > canvas.width() / 2.0

    # Flèche du Nord (haut droite) : zone réservée, aucune étiquette.
    _place_point_at(canvas.width() - 26.0, 34.0)
    assert "a.jpg" not in canvas._placed_labels

    # Barre d'échelle (bas gauche) : zone réservée, aucune étiquette.
    _place_point_at(40.0, canvas.height() - 20.0)
    assert "a.jpg" not in canvas._placed_labels

    # Bord droit : repli miroir à gauche du point.
    _place_point_at(canvas.width() - 20.0, canvas.height() / 2.0)
    rect = canvas._placed_labels["a.jpg"]
    assert rect.right() < canvas.width() - 20.0

    # Hors viewport (même avec la marge de 160 px) : aucun calcul d'étiquette.
    _place_point_at(canvas.width() + 400.0, canvas.height() / 2.0)
    assert canvas._placed_labels == {}


def test_label_mode_change_preserves_view_and_png_export_reflects_labels(
    make_gps_view,
    modal_dialogs,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    qt_app,
) -> None:
    view = make_gps_view()
    view.show()
    qt_app.processEvents()
    view.set_data(
        [
            make_photo(
                "a.jpg",
                gps=make_gps(latitude=48.8566, longitude=2.3522, altitude_m=110.0),
            ),
            make_photo(
                "b.jpg",
                gps=make_gps(latitude=48.8576, longitude=2.3532, altitude_m=120.0),
            ),
        ]
    )
    qt_app.processEvents()
    view.canvas._px_per_m = 3.5
    view.canvas._center_east_m = 1.5
    view.canvas._center_north_m = -2.5
    view.canvas._needs_fit = False

    view.label_combo.setCurrentIndex(view.label_combo.findData("Fichier"))
    qt_app.processEvents()
    assert view.canvas._px_per_m == pytest.approx(3.5)
    assert view.canvas._center_east_m == pytest.approx(1.5)
    assert view.canvas._center_north_m == pytest.approx(-2.5)

    out_none = tmp_path / "carte_sans_etiquettes.png"
    out_labels = tmp_path / "carte_avec_etiquettes.png"
    target = {"path": out_none}
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        lambda *_args: (str(target["path"]), "Images PNG (*.png)"),
    )
    view.label_combo.setCurrentIndex(view.label_combo.findData("Aucune"))
    view.export_png()
    target["path"] = out_labels
    view.label_combo.setCurrentIndex(view.label_combo.findData("Fichier"))
    view.export_png()

    assert out_none.is_file()
    assert out_labels.is_file()
    with Image.open(out_none) as img_none, Image.open(out_labels) as img_labels:
        assert img_none.format == "PNG"
        assert img_labels.format == "PNG"
        assert img_none.size == img_labels.size
        data_none = img_none.convert("RGB").tobytes()
        data_labels = img_labels.convert("RGB").tobytes()
    assert data_none != data_labels


def test_results_panel_session_labels_and_selection_integration(
    make_main_window, fake_exiftool_client, monkeypatch: pytest.MonkeyPatch, qt_app
) -> None:
    window = make_main_window(exiftool_client=fake_exiftool_client)
    t0 = datetime(2026, 6, 1, 10, 0, 0)
    photos = [
        make_photo(
            "s1a.jpg",
            gps=make_gps(latitude=48.8566, longitude=2.3522, altitude_m=100.0),
            datetime_original=t0,
        ),
        make_photo(
            "s1b.jpg",
            gps=make_gps(latitude=48.8567, longitude=2.3523, altitude_m=101.0),
            datetime_original=t0 + timedelta(seconds=10),
        ),
        make_photo(
            "s2a.jpg",
            gps=make_gps(latitude=48.8580, longitude=2.3560, altitude_m=120.0),
            datetime_original=t0 + timedelta(hours=2),
        ),
        make_photo(
            "s2b.jpg",
            gps=make_gps(latitude=48.8582, longitude=2.3562, altitude_m=121.0),
            datetime_original=t0 + timedelta(hours=2, seconds=10),
        ),
        make_photo(
            "undated.jpg",
            gps=make_gps(latitude=48.8569, longitude=2.3540, altitude_m=110.0),
            datetime_original=None,
        ),
    ]
    report = make_report(photos=photos, source_path=Path("chantier_sessions"))

    window.session.report = report
    window.session.store = DecisionStore(report)
    window.session.photos_by_path = {p.relative_path: p for p in report.photos}
    window.resize(1280, 800)
    window.show()
    window.space_stack.setCurrentIndex(1)
    qt_app.processEvents()

    panel = window.results_panel
    gps = panel.gps_map
    panel.begin_report(report)
    panel.finish_report(report, tuple(photos))
    panel.gps_view_button.click()
    qt_app.processEvents()

    assert _session_texts(gps) == [
        "Session : Toutes",
        "Session : 1 (2)",
        "Session : 2 (2)",
    ]
    assert gps.session_combo.isEnabled()

    # Sélection partagée : changer de session ne l'écrase pas et n'émet rien.
    panel._select_paths_in_views(["s1a.jpg", "s2b.jpg"])
    qt_app.processEvents()
    assert gps.selected_paths() == ["s1a.jpg", "s2b.jpg"]
    emitted: list[list[str]] = []
    gps.selectionChanged.connect(emitted.append)

    gps.session_combo.setCurrentIndex(gps.session_combo.findData(0))
    qt_app.processEvents()
    assert gps._selected_session == 0
    assert gps.selected_paths() == ["s1a.jpg"]
    assert emitted == []
    assert panel._selected_paths() == ["s1a.jpg", "s2b.jpg"]

    gps.session_combo.setCurrentIndex(0)
    qt_app.processEvents()
    assert gps.selected_paths() == ["s1a.jpg", "s2b.jpg"]

    # Un clic utilisateur remplace la sélection mémorisée : s2b ne ressuscite pas.
    gps.session_combo.setCurrentIndex(gps.session_combo.findData(0))
    qt_app.processEvents()
    QTest.mouseClick(
        gps.canvas,
        Qt.LeftButton,
        Qt.NoModifier,
        _screen_point_of(gps, "s1a.jpg"),
    )
    qt_app.processEvents()
    assert panel._selected_paths() == ["s1a.jpg"]
    gps.session_combo.setCurrentIndex(0)
    qt_app.processEvents()
    assert gps.selected_paths() == ["s1a.jpg"]

    # Localiser une photo d'une autre session bascule automatiquement sur elle.
    gps.session_combo.setCurrentIndex(gps.session_combo.findData(0))
    qt_app.processEvents()
    panel._show_photo_in_gps_map("s2a.jpg")
    qt_app.processEvents()
    assert panel.view_stack.currentWidget() is gps
    assert gps._selected_session == 1
    assert gps.session_combo.currentData() == 1
    assert gps.selected_paths() == ["s2a.jpg"]
    assert panel._selected_paths() == ["s2a.jpg"]
    pt_s2a = gps._projection.points_by_path["s2a.jpg"]
    assert gps.canvas._center_east_m == pytest.approx(pt_s2a.east_m)
    assert gps.canvas._center_north_m == pytest.approx(pt_s2a.north_m)

    # Une photo sans date bascule sur « Toutes » et y est centrée.
    assert gps.select_path("undated.jpg") is True
    qt_app.processEvents()
    assert gps._selected_session is None
    assert gps.session_combo.currentData() == -1
    assert panel._selected_paths() == ["undated.jpg"]

    # Statut modifié en session isolée : pas de filter_projection(), statuts des
    # autres sessions conservés dans _statuses, zoom et centre préservés.
    assert gps.select_path("s2a.jpg") is True
    gps.session_combo.setCurrentIndex(gps.session_combo.findData(1))
    qt_app.processEvents()
    assert gps._selected_session == 1
    assert gps.selected_paths() == ["s2a.jpg"]
    saved_scale = gps.canvas._px_per_m
    saved_center = (
        gps.canvas._center_east_m,
        gps.canvas._center_north_m,
    )
    filter_calls: list[object] = []
    orig_filter_projection = gps_map_mod.filter_projection

    def tracked_filter_projection(*args, **kwargs):
        filter_calls.append(args)
        return orig_filter_projection(*args, **kwargs)

    monkeypatch.setattr(gps_map_mod, "filter_projection", tracked_filter_projection)
    _open_context_menu(
        gps.canvas, monkeypatch, trigger_prefix="Rejeter la sélection"
    )
    qt_app.processEvents()
    assert filter_calls == []
    assert window.session.store.status_of("s2a.jpg") == PhotoStatus.REJECTED
    assert gps._statuses["s2a.jpg"] == PhotoStatus.REJECTED
    assert gps._statuses["s1a.jpg"] != PhotoStatus.REJECTED
    assert gps.canvas._nodes_by_path["s2a.jpg"].status == PhotoStatus.REJECTED
    assert gps.canvas._px_per_m == pytest.approx(saved_scale)
    assert (
        gps.canvas._center_east_m,
        gps.canvas._center_north_m,
    ) == pytest.approx(saved_center)
    monkeypatch.setattr(gps_map_mod, "filter_projection", orig_filter_projection)

    # Filtrage : la numérotation des sessions reste stable et les compteurs
    # suivent le filtre courant.
    panel.filter_bar.search.setText("s2a")
    qt_app.processEvents()
    assert _session_texts(gps) == ["Session : Toutes", "Session : 2 (1)"]
    assert gps._selected_session == 1
    assert gps.session_combo.currentData() == 1
    assert set(gps._projection.points_by_path) == {"s2a.jpg"}

    # Masquer toute la session isolée replie automatiquement vers « Toutes ».
    panel.filter_bar.search.setText("s1a")
    qt_app.processEvents()
    assert _session_texts(gps) == ["Session : Toutes", "Session : 1 (1)"]
    assert gps._selected_session is None
    assert gps.session_combo.currentData() == -1
    assert not gps.session_combo.isEnabled()
    assert set(gps._projection.points_by_path) == {"s1a.jpg"}
    panel.filter_bar.search.clear()
    qt_app.processEvents()
    assert gps._selected_session is None
    assert gps.session_combo.isEnabled()

    # reset() vide les sessions mais conserve le mode d'étiquettes choisi.
    gps.label_combo.setCurrentIndex(gps.label_combo.findData("Ordre"))
    qt_app.processEvents()
    gps.session_combo.setCurrentIndex(gps.session_combo.findData(1))
    qt_app.processEvents()
    panel.reset()
    qt_app.processEvents()
    assert gps._selected_session is None
    assert gps._base_sessions == ()
    assert not gps._last_external_selection
    assert not gps.session_combo.isEnabled()
    assert _session_texts(gps) == ["Session : Toutes"]
    assert gps.label_combo.currentData() == "Ordre"