"""Tests unitaires autonomes de ResultsPanel (sans MainWindow)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast

import pytest
from PySide6.QtCore import QItemSelectionModel, QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QLabel,
    QMessageBox,
    QScrollArea,
    QSplitter,
    QStackedWidget,
)

import gui.results_view as results_view_mod
from config.defaults import default_config
from core.decisions import DecisionStore
from core.duplicates import EMPTY_DUPLICATE_PLAN, DuplicateGroupPlan, DuplicatePlan
from core.models import PhotoStatus, ReadResult, Scope, Severity
from gui import results_panel as results_panel_module
from gui.photo_detail import EMPTY_MESSAGE
from gui.results_panel import ResultsPanel
from gui.results_view import RejectColumnDelegate, TableColumn
from gui.session import Session
from gui.worker_runner import WorkerCoordinator, WorkerTask
from readers.exiftool_client import ExifToolClient
from rules.profile import DEFAULT_FOCAL_ROUNDING_MM, KIND_FILTER_LABELS, group_key
from tests.factories import (
    make_finding,
    make_gps,
    make_operation,
    make_photo,
    make_preparation_summary,
    make_report,
    make_summary,
)
from tests.gui.results_view_helpers import column_position


class _DummyExifToolClient:
    available = True


def _build_default_report(tmp_path: Path):
    photos = (
        make_photo(
            "a.jpg",
            camera_make="Canon",
            camera_model="EOS R5",
            focal_length_mm=35.0,
            format="JPEG",
            datetime_original=datetime(2026, 1, 1, 10, 0, 0),
        ),
        make_photo(
            "b.jpg",
            camera_make="Nikon",
            camera_model="Z7",
            focal_length_mm=50.0,
            format="PNG",
            datetime_original=datetime(2026, 1, 1, 10, 1, 0),
        ),
        make_photo(
            "broken.jpg",
            read_result=ReadResult.UNREADABLE,
            read_error="corrompu",
            datetime_original=None,
            camera_make=None,
            camera_model=None,
            format=None,
        ),
    )
    findings = (
        make_finding("iso_high", Severity.ATTENTION, ("a.jpg",), message="ISO élevé"),
        make_finding(
            "duplicate_exact",
            Severity.AVERTISSEMENT,
            ("a.jpg", "b.jpg"),
            scope=Scope.DATASET,
        ),
    )
    return make_report(
        photos=photos,
        findings=findings,
        summary=make_summary(
            total_files_detected=3, images_supported=3, unreadable_files=1
        ),
        source_path=tmp_path,
        default_dataset_name="Site",
    )


def _create_panel(
    qtbot,
    *,
    selected_paths_override=None,
    panel_cls=ResultsPanel,
):
    session = Session(
        config=default_config(),
        exiftool_client=cast(ExifToolClient, _DummyExifToolClient()),
    )
    coordinator = WorkerCoordinator()
    panel = panel_cls(
        session,
        coordinator,
        selected_paths_override=selected_paths_override,
    )
    qtbot.addWidget(panel)
    return panel, session, coordinator


@pytest.fixture
def panel_env(qtbot, tmp_path: Path):
    report = _build_default_report(tmp_path)
    panel, session, coordinator = _create_panel(qtbot)
    return panel, session, coordinator, report


def _load_report(panel, session, report, *, duplicate_plan=None):
    session.report = report
    session.store = DecisionStore(report)
    session.photos_by_path = {p.relative_path: p for p in report.photos}
    session.duplicates = EMPTY_DUPLICATE_PLAN
    panel.begin_report(report)
    if duplicate_plan is not None:
        panel.apply_duplicate_plan(duplicate_plan)
        session.duplicates = duplicate_plan
    visible = tuple(
        p for p in report.photos if p.relative_path not in session.duplicates.rejected
    )
    panel.finish_report(report, visible)
    return visible


class TestResultsPanelStandalone:
    def test_initial_state_and_empty_controls(self, panel_env) -> None:
        panel, _session, _coord, _report = panel_env

        assert panel.isHidden() is True
        assert panel.title() == "Résultats : explorer, filtrer et trier"
        assert panel.model.rowCount() == 0
        assert panel.table_view_button.isChecked() is True
        assert panel.gallery_view_button.isChecked() is False
        assert panel.timeline_view_button.isChecked() is False
        assert panel.profile_view_button.isChecked() is False
        assert panel.profile_view_button.text() == "Profil dataset"
        assert panel.view_stack.currentWidget() is panel.table
        assert panel.group_chip.isHidden() is True
        assert panel.view_count_label.text() == ""
        assert panel.detail_label.text() == EMPTY_MESSAGE

        panel.set_decision_controls_enabled(True)
        assert panel.reject_all_button.isEnabled() is False
        assert panel.reject_filtered_button.isEnabled() is False
        assert panel.clear_rejections_button.isEnabled() is False

        panel._refresh_view_count()
        assert panel.reject_filtered_button.text() == "Rejeter la vue filtrée"
        assert panel.reject_filtered_button.isEnabled() is False
        assert panel.reject_filtered_button.toolTip() == ""

    def test_begin_and_finish_populate_and_emit_summary(self, panel_env) -> None:
        panel, session, _coord, report = panel_env
        summaries: list[str] = []
        panel.status_summary_changed.connect(summaries.append)

        # Sans store : refresh_status_counts est sans effet
        panel.refresh_status_counts()
        assert summaries == []

        _load_report(panel, session, report)

        assert panel.isHidden() is False
        assert panel.model.rowCount() == 3
        assert panel.proxy.rowCount() == 3
        assert panel._focal_rounding == DEFAULT_FOCAL_ROUNDING_MM
        assert panel.gallery._source_path is not None
        assert Path(panel.gallery._source_path) == report.source_path
        assert panel.table._source_path is not None
        assert Path(panel.table._source_path) == report.source_path
        assert panel.view_count_label.text() == "3 photographies"
        assert panel.reject_filtered_button.text() == "Rejeter la vue filtrée (3)"
        assert panel.reject_filtered_button.isEnabled() is True
        assert summaries
        assert summaries[-1] == (
            "Conservées : 2 — "
            "<span style='color:#6b7280; font-weight:bold;'>Rejetées : 0</span> — "
            "Non exploitables : 1 — Total : 3"
        )

    def test_begin_and_finish_custom_rounding_and_profile_notes(
        self, qtbot, tmp_path: Path
    ) -> None:
        panel, session, _coord = _create_panel(qtbot)
        photo = make_photo("solo.jpg", format="JPEG")
        finding_profile = replace(
            make_finding(
                "capture_span",
                Severity.ATTENTION,
                ("solo.jpg",),
                scope=Scope.DATASET,
                message="Prise de vue étendue",
            ),
            recommendation="Vérifier l'horloge.",
        )
        report = make_report(
            photos=(photo,),
            findings=(finding_profile,),
            summary=make_summary(total_files_detected=1, images_supported=1),
            source_path=tmp_path,
            default_dataset_name="Solo",
        )
        cfg = dict(report.analysis_config)
        cfg["analysis"] = {**dict(cfg.get("analysis", {})), "focal_group_rounding_mm": 2.5}
        report = replace(report, analysis_config=cfg)

        _load_report(panel, session, report)

        assert panel._focal_rounding == 2.5
        assert panel.proxy.focal_rounding_mm == 2.5
        assert panel.view_count_label.text() == "1 photographie"

        panel.filter_bar.search.setText("inexistant")
        assert panel.proxy.rowCount() == 0
        assert panel.view_count_label.text() == "0 sur 1 photographie"
        assert panel.reject_filtered_button.text() == "Rejeter la vue filtrée (0)"
        assert panel.reject_filtered_button.isEnabled() is False

    def test_view_buttons_switch_stack_and_toggle_count_visibility(
        self, panel_env
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)

        panel.gallery_view_button.click()
        assert panel.view_stack.currentWidget() is panel.gallery
        assert panel.gallery_view_button.isChecked() is True
        assert panel.table_view_button.isChecked() is False
        assert panel.view_count_label.isHidden() is False

        panel.timeline_view_button.click()
        assert panel.view_stack.currentWidget() is panel.timeline
        assert panel.timeline_view_button.isChecked() is True
        assert panel.view_count_label.isHidden() is False

        panel.profile_view_button.click()
        assert panel.view_stack.currentWidget() is panel.profile_view
        assert panel.profile_view_button.isChecked() is True
        assert panel.view_count_label.isHidden() is True

        panel.table_view_button.click()
        assert panel.view_stack.currentWidget() is panel.table
        assert panel.table_view_button.isChecked() is True
        assert panel.view_count_label.isHidden() is False

    def test_gallery_show_in_table_switches_selects_and_keeps_filters(
        self, panel_env
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)

        panel.gallery_view_button.click()
        assert panel.view_stack.currentWidget() is panel.gallery

        # Filtre actif : la photo demandée reste visible dans le proxy filtré.
        panel.filter_bar.search.setText("b.jpg")
        assert panel._filtered_paths() == ["b.jpg"]
        panel.gallery.showInTableRequested.emit("b.jpg")

        assert panel.view_stack.currentWidget() is panel.table
        assert panel.table_view_button.isChecked() is True
        assert panel.gallery_view_button.isChecked() is False
        assert panel.filter_bar.search.text() == "b.jpg"
        assert panel._filtered_paths() == ["b.jpg"]
        selected_rows = panel.table.selectionModel().selectedRows()
        assert len(selected_rows) == 1
        source_index = panel.proxy.mapToSource(selected_rows[0])
        assert panel.model.relative_path(source_index.row()) == "b.jpg"
        assert panel.table.currentIndex().row() == selected_rows[0].row()
        assert "b.jpg" in panel.detail_label.text()

        # Chemin inconnu ou filtré hors proxy : aucun changement de vue.
        panel.gallery_view_button.click()
        panel.filter_bar.search.setText("a.jpg")
        panel.gallery.showInTableRequested.emit("b.jpg")
        assert panel.view_stack.currentWidget() is panel.gallery
        panel.gallery.showInTableRequested.emit("inconnu.jpg")
        assert panel.view_stack.currentWidget() is panel.gallery

    def test_timeline_show_in_table_switches_selects_and_keeps_filters(
        self, panel_env
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)

        panel.timeline_view_button.click()
        assert panel.view_stack.currentWidget() is panel.timeline

        panel.filter_bar.search.setText("b.jpg")
        assert panel._filtered_paths() == ["b.jpg"]
        panel.timeline.showInTableRequested.emit("b.jpg")

        assert panel.view_stack.currentWidget() is panel.table
        assert panel.table_view_button.isChecked() is True
        assert panel.timeline_view_button.isChecked() is False
        assert panel.filter_bar.search.text() == "b.jpg"
        assert panel._filtered_paths() == ["b.jpg"]
        selected_rows = panel.table.selectionModel().selectedRows()
        assert len(selected_rows) == 1
        source_index = panel.proxy.mapToSource(selected_rows[0])
        assert panel.model.relative_path(source_index.row()) == "b.jpg"
        assert panel.table.currentIndex().row() == selected_rows[0].row()
        assert "b.jpg" in panel.detail_label.text()

        # Chemin inconnu ou filtré hors proxy : aucun changement de vue.
        panel.timeline_view_button.click()
        panel.filter_bar.search.setText("a.jpg")
        panel.timeline.showInTableRequested.emit("b.jpg")
        assert panel.view_stack.currentWidget() is panel.timeline
        panel.timeline.showInTableRequested.emit("inconnu.jpg")
        assert panel.view_stack.currentWidget() is panel.timeline

    def test_timeline_show_in_gallery_switches_selects_and_keeps_filters(
        self, panel_env
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)

        panel.timeline_view_button.click()
        assert panel.view_stack.currentWidget() is panel.timeline

        panel.filter_bar.search.setText("b.jpg")
        assert panel._filtered_paths() == ["b.jpg"]
        panel.timeline.showInGalleryRequested.emit("b.jpg")

        assert panel.view_stack.currentWidget() is panel.gallery
        assert panel.gallery_view_button.isChecked() is True
        assert panel.timeline_view_button.isChecked() is False
        assert panel.filter_bar.search.text() == "b.jpg"
        assert panel._filtered_paths() == ["b.jpg"]
        assert panel.gallery.selected_paths() == ["b.jpg"]
        current = panel.gallery.currentIndex()
        assert current.isValid()
        assert (
            panel.model.relative_path(panel.proxy.mapToSource(current).row())
            == "b.jpg"
        )
        selected_rows = panel.table.selectionModel().selectedRows()
        assert len(selected_rows) == 1
        source_index = panel.proxy.mapToSource(selected_rows[0])
        assert panel.model.relative_path(source_index.row()) == "b.jpg"
        assert "b.jpg" in panel.detail_label.text()

        # Chemin inconnu ou filtré hors proxy : aucun changement de vue.
        panel.timeline_view_button.click()
        panel.filter_bar.search.setText("a.jpg")
        panel.timeline.showInGalleryRequested.emit("b.jpg")
        assert panel.view_stack.currentWidget() is panel.timeline
        panel.timeline.showInGalleryRequested.emit("inconnu.jpg")
        assert panel.view_stack.currentWidget() is panel.timeline

    def test_timeline_show_in_gps_map_switches_centers_and_keeps_filters(
        self, qtbot, tmp_path: Path
    ) -> None:
        from tests.factories import make_gps

        report = make_report(
            photos=(
                make_photo(
                    "a.jpg",
                    gps=make_gps(latitude=48.8566, longitude=2.3522),
                    datetime_original=datetime(2026, 1, 1, 10, 0, 0),
                ),
                make_photo(
                    "b.jpg",
                    gps=make_gps(latitude=48.8666, longitude=2.3622),
                    datetime_original=datetime(2026, 1, 1, 10, 1, 0),
                ),
                make_photo(
                    "sans_gps.jpg",
                    gps=None,
                    datetime_original=datetime(2026, 1, 1, 10, 2, 0),
                ),
            ),
            summary=make_summary(total_files_detected=3, images_supported=3),
            source_path=tmp_path,
            default_dataset_name="Site",
        )
        panel, session, _coord = _create_panel(qtbot)
        _load_report(panel, session, report)

        panel.timeline_view_button.click()
        assert panel.view_stack.currentWidget() is panel.timeline

        panel.filter_bar.search.setText("b.jpg")
        assert panel._filtered_paths() == ["b.jpg"]
        panel.timeline.showInGpsMapRequested.emit("b.jpg")

        assert panel.view_stack.currentWidget() is panel.gps_map
        assert panel.gps_view_button.isChecked() is True
        assert panel.timeline_view_button.isChecked() is False
        assert panel.filter_bar.search.text() == "b.jpg"
        assert panel._filtered_paths() == ["b.jpg"]
        assert panel.gps_map.selected_paths() == ["b.jpg"]
        pt_b = panel.gps_map._projection.points_by_path["b.jpg"]
        assert panel.gps_map.canvas._center_east_m == pytest.approx(pt_b.east_m)
        assert panel.gps_map.canvas._center_north_m == pytest.approx(pt_b.north_m)
        selected_rows = panel.table.selectionModel().selectedRows()
        assert len(selected_rows) == 1
        source_index = panel.proxy.mapToSource(selected_rows[0])
        assert panel.model.relative_path(source_index.row()) == "b.jpg"
        assert "b.jpg" in panel.detail_label.text()

        # Photo sans GPS ou chemin inconnu : aucun changement de vue.
        panel.filter_bar.search.clear()
        panel.timeline_view_button.click()
        panel.timeline.showInGpsMapRequested.emit("sans_gps.jpg")
        assert panel.view_stack.currentWidget() is panel.timeline
        panel.timeline.showInGpsMapRequested.emit("inconnu.jpg")
        assert panel.view_stack.currentWidget() is panel.timeline

    def test_gallery_show_in_timeline_switches_selects_and_keeps_filters(
        self, panel_env
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)

        panel.gallery_view_button.click()
        assert panel.view_stack.currentWidget() is panel.gallery

        panel.filter_bar.search.setText("b.jpg")
        assert panel._filtered_paths() == ["b.jpg"]
        panel.gallery.showInTimelineRequested.emit("b.jpg")

        assert panel.view_stack.currentWidget() is panel.timeline
        assert panel.timeline_view_button.isChecked() is True
        assert panel.gallery_view_button.isChecked() is False
        assert panel.filter_bar.search.text() == "b.jpg"
        assert panel._filtered_paths() == ["b.jpg"]
        assert panel.timeline.selected_paths() == ["b.jpg"]
        selected_rows = panel.table.selectionModel().selectedRows()
        assert len(selected_rows) == 1
        source_index = panel.proxy.mapToSource(selected_rows[0])
        assert panel.model.relative_path(source_index.row()) == "b.jpg"
        assert "b.jpg" in panel.detail_label.text()

        # Photo sans date ou chemin inconnu : aucun changement de vue.
        panel.gallery_view_button.click()
        panel.gallery.showInTimelineRequested.emit("broken.jpg")
        assert panel.view_stack.currentWidget() is panel.gallery
        panel.gallery.showInTimelineRequested.emit("inconnu.jpg")
        assert panel.view_stack.currentWidget() is panel.gallery

    def test_gallery_show_in_gps_map_switches_centers_and_keeps_filters(
        self, qtbot, tmp_path: Path
    ) -> None:
        from tests.factories import make_gps

        report = make_report(
            photos=(
                make_photo(
                    "a.jpg",
                    gps=make_gps(latitude=48.8566, longitude=2.3522),
                    datetime_original=datetime(2026, 1, 1, 10, 0, 0),
                ),
                make_photo(
                    "b.jpg",
                    gps=make_gps(latitude=48.8666, longitude=2.3622),
                    datetime_original=datetime(2026, 1, 1, 10, 1, 0),
                ),
                make_photo("sans_gps.jpg", gps=None),
            ),
            summary=make_summary(total_files_detected=3, images_supported=3),
            source_path=tmp_path,
            default_dataset_name="Site",
        )
        panel, session, _coord = _create_panel(qtbot)
        _load_report(panel, session, report)

        panel.gallery_view_button.click()
        assert panel.view_stack.currentWidget() is panel.gallery

        panel.filter_bar.search.setText("b.jpg")
        assert panel._filtered_paths() == ["b.jpg"]
        panel.gallery.showInGpsMapRequested.emit("b.jpg")

        assert panel.view_stack.currentWidget() is panel.gps_map
        assert panel.gps_view_button.isChecked() is True
        assert panel.gallery_view_button.isChecked() is False
        assert panel.filter_bar.search.text() == "b.jpg"
        assert panel._filtered_paths() == ["b.jpg"]
        assert panel.gps_map.selected_paths() == ["b.jpg"]
        pt_b = panel.gps_map._projection.points_by_path["b.jpg"]
        assert panel.gps_map.canvas._center_east_m == pytest.approx(pt_b.east_m)
        assert panel.gps_map.canvas._center_north_m == pytest.approx(pt_b.north_m)
        selected_rows = panel.table.selectionModel().selectedRows()
        assert len(selected_rows) == 1
        source_index = panel.proxy.mapToSource(selected_rows[0])
        assert panel.model.relative_path(source_index.row()) == "b.jpg"
        assert "b.jpg" in panel.detail_label.text()

        # Photo sans GPS ou chemin inconnu : aucun changement de vue.
        panel.filter_bar.search.clear()
        panel.gallery_view_button.click()
        panel.gallery.showInGpsMapRequested.emit("sans_gps.jpg")
        assert panel.view_stack.currentWidget() is panel.gallery
        panel.gallery.showInGpsMapRequested.emit("inconnu.jpg")
        assert panel.view_stack.currentWidget() is panel.gallery

    def test_timeline_selection_propagates_and_updates_detail(self, panel_env) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)

        panel.timeline_view_button.click()
        panel.timeline.select_entry(1, additive=False)
        assert panel._selected_paths() == ["b.jpg"]
        assert "b.jpg" in panel.detail_label.text()
        assert panel.table.selectionModel().selectedRows()
        assert panel.gallery.selectionModel().selectedIndexes()

        panel.timeline.select_entry(1, additive=True)
        assert panel.table.selectionModel().selectedRows() == []
        assert panel.gallery.selectionModel().selectedIndexes() == []
        assert panel.detail_label.text() == EMPTY_MESSAGE

    def test_gallery_multi_selection_propagates_and_batch_rejects(
        self, panel_env
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)
        panel.gallery_view_button.click()
        assert panel.view_stack.currentWidget() is panel.gallery

        selection = panel.gallery.selectionModel()
        reject_column = column_position(panel.model, "reject")
        for path in ("a.jpg", "b.jpg"):
            row = panel.model.row_of(path)
            assert row is not None
            selection.select(
                panel.proxy.mapFromSource(panel.model.index(row, reject_column)),
                QItemSelectionModel.Select,
            )

        assert panel.gallery.selected_paths() == ["a.jpg", "b.jpg"]
        assert panel._selected_paths() == ["a.jpg", "b.jpg"]
        # Dernière photographie ajoutée à la sélection = photo principale du détail.
        assert panel._selected_summary() == ("b.jpg", 2)
        table_selected = [
            panel.model.relative_path(panel.proxy.mapToSource(idx).row())
            for idx in panel.table.selectionModel().selectedRows()
        ]
        assert sorted(table_selected) == ["a.jpg", "b.jpg"]
        assert "b.jpg" in panel.detail_label.text()

        # Rejet par lot émis par le menu multi-sélection de la Galerie.
        panel.gallery.rejectionRequested.emit(["a.jpg", "b.jpg"], True)
        assert session.store is not None
        assert session.store.status_of("a.jpg") == PhotoStatus.REJECTED
        assert session.store.status_of("b.jpg") == PhotoStatus.REJECTED
        assert panel.model.status_code("a.jpg") == PhotoStatus.REJECTED.value
        assert panel.model.status_code("b.jpg") == PhotoStatus.REJECTED.value

        # Vider la sélection de la Galerie vide aussi les 4 vues et le détail.
        selection.clearSelection()
        assert panel._selected_paths() == []
        assert panel.table.selectionModel().selectedRows() == []
        assert panel.timeline.selected_paths() == []
        assert panel.gps_map.selected_paths() == []
        assert panel.detail_label.text() == EMPTY_MESSAGE

    def test_table_selection_propagates_and_context_menu_relays(
        self, qtbot, tmp_path: Path
    ) -> None:
        from tests.factories import make_gps

        t0 = datetime(2026, 1, 1, 10, 0, 0)
        report = make_report(
            photos=(
                make_photo(
                    "a.jpg",
                    gps=make_gps(latitude=48.8566, longitude=2.3522),
                    datetime_original=t0,
                ),
                make_photo(
                    "b.jpg",
                    gps=make_gps(latitude=48.8666, longitude=2.3622),
                    datetime_original=t0 + timedelta(minutes=1),
                ),
                make_photo(
                    "broken.jpg",
                    read_result=ReadResult.UNREADABLE,
                    read_error="corrompu",
                    datetime_original=None,
                    camera_make=None,
                    camera_model=None,
                    format=None,
                ),
            ),
            summary=make_summary(total_files_detected=3, images_supported=3),
            source_path=tmp_path,
            default_dataset_name="Site",
        )
        panel, session, _coord = _create_panel(qtbot)
        _load_report(panel, session, report)
        assert panel.view_stack.currentWidget() is panel.table

        selection = panel.table.selectionModel()
        file_column = column_position(panel.model, "file")

        def select_rows(*paths: str) -> None:
            selection.clearSelection()
            for path in paths:
                row = panel.model.row_of(path)
                assert row is not None
                proxy_index = panel.proxy.mapFromSource(
                    panel.model.index(row, file_column)
                )
                selection.select(
                    proxy_index,
                    QItemSelectionModel.Select | QItemSelectionModel.Rows,
                )

        # La sélection du Tableau est propagée aux 4 vues et au détail.
        select_rows("a.jpg", "b.jpg")
        assert panel.table.selected_paths() == ["a.jpg", "b.jpg"]
        assert panel.gallery.selected_paths() == ["a.jpg", "b.jpg"]
        assert panel.timeline.selected_paths() == ["a.jpg", "b.jpg"]
        assert panel.gps_map.selected_paths() == ["a.jpg", "b.jpg"]
        assert panel._selected_paths() == ["a.jpg", "b.jpg"]
        assert panel._selected_summary() == ("b.jpg", 2)
        assert "b.jpg" in panel.detail_label.text()
        selection.clearSelection()
        assert panel.table.selected_paths() == []
        assert panel.gallery.selected_paths() == []
        assert panel.timeline.selected_paths() == []
        assert panel.gps_map.selected_paths() == []
        assert panel.detail_label.text() == EMPTY_MESSAGE

        # Rejet par lot émis par le menu contextuel du Tableau.
        panel.table.rejectionRequested.emit(["a.jpg", "b.jpg"], True)
        assert session.store is not None
        assert session.store.status_of("a.jpg") == PhotoStatus.REJECTED
        assert session.store.status_of("b.jpg") == PhotoStatus.REJECTED
        assert panel.model.status_code("a.jpg") == PhotoStatus.REJECTED.value
        assert panel.model.status_code("b.jpg") == PhotoStatus.REJECTED.value

        # Relais de navigation croisée depuis le Tableau.
        select_rows("b.jpg")
        panel.table.showInGalleryRequested.emit("b.jpg")
        assert panel.view_stack.currentWidget() is panel.gallery
        assert panel.gallery_view_button.isChecked() is True
        assert panel.gallery.selected_paths() == ["b.jpg"]
        assert panel.table.selected_paths() == ["b.jpg"]
        assert "b.jpg" in panel.detail_label.text()

        panel.table.showInTimelineRequested.emit("b.jpg")
        assert panel.view_stack.currentWidget() is panel.timeline
        assert panel.timeline.selected_paths() == ["b.jpg"]
        assert panel.gallery.selected_paths() == ["b.jpg"]
        assert panel.table.selected_paths() == ["b.jpg"]

        panel.table.showInGpsMapRequested.emit("b.jpg")
        assert panel.view_stack.currentWidget() is panel.gps_map
        assert panel.gps_map.selected_paths() == ["b.jpg"]
        point_b = panel.gps_map._projection.points_by_path["b.jpg"]
        assert panel.gps_map.canvas._center_east_m == pytest.approx(point_b.east_m)
        assert panel.gps_map.canvas._center_north_m == pytest.approx(point_b.north_m)
        assert "b.jpg" in panel.detail_label.text()

        # Chemin filtré hors du proxy : aucun changement de vue.
        panel.table_view_button.click()
        panel.filter_bar.search.setText("a.jpg")
        panel.table.showInGalleryRequested.emit("b.jpg")
        assert panel.view_stack.currentWidget() is panel.table
        panel.table.showInTimelineRequested.emit("inconnu.jpg")
        assert panel.view_stack.currentWidget() is panel.table
        panel.table.showInGpsMapRequested.emit("inconnu.jpg")
        assert panel.view_stack.currentWidget() is panel.table

    @staticmethod
    def _shared_selection_report(tmp_path: Path):
        t0 = datetime(2026, 1, 1, 10, 0, 0)
        return make_report(
            photos=(
                make_photo(
                    "a.jpg",
                    gps=make_gps(latitude=48.8566, longitude=2.3522),
                    datetime_original=t0,
                ),
                make_photo(
                    "b.jpg",
                    gps=make_gps(latitude=48.8666, longitude=2.3622),
                    datetime_original=t0 + timedelta(minutes=1),
                ),
                make_photo(
                    "c.jpg",
                    gps=None,
                    datetime_original=t0 + timedelta(minutes=2),
                ),
                make_photo(
                    "undated.jpg",
                    gps=make_gps(latitude=48.8466, longitude=2.3422),
                    datetime_original=None,
                ),
            ),
            summary=make_summary(total_files_detected=4, images_supported=4),
            source_path=tmp_path,
            default_dataset_name="Site",
        )

    @staticmethod
    def _keyboard_selection_report(tmp_path: Path):
        t0 = datetime(2026, 1, 1, 10, 0, 0)
        photos = tuple(
            make_photo(f"{name}.jpg", datetime_original=t0 + timedelta(minutes=index))
            for index, name in enumerate("abcdef")
        )
        return make_report(
            photos=photos,
            summary=make_summary(total_files_detected=6, images_supported=6),
            source_path=tmp_path,
            default_dataset_name="Site",
        )

    @staticmethod
    def _select_rows(panel, *paths: str) -> None:
        selection = panel.table.selectionModel()
        selection.clearSelection()
        file_column = column_position(panel.model, "file")
        for path in paths:
            row = panel.model.row_of(path)
            assert row is not None
            proxy_index = panel.proxy.mapFromSource(
                panel.model.index(row, file_column)
            )
            selection.select(
                proxy_index,
                QItemSelectionModel.Select | QItemSelectionModel.Rows,
            )

    def test_shared_selection_across_four_views_and_detail_persistence(
        self, qtbot, tmp_path: Path
    ) -> None:
        panel, session, _coord = _create_panel(qtbot)
        _load_report(panel, session, self._shared_selection_report(tmp_path))

        self._select_rows(panel, "a.jpg")
        assert panel._selected_summary() == ("a.jpg", 1)
        assert panel.table.selected_paths() == ["a.jpg"]
        assert panel.gallery.selected_paths() == ["a.jpg"]
        assert panel.timeline.selected_paths() == ["a.jpg"]
        assert panel.gps_map.selected_paths() == ["a.jpg"]
        assert "a.jpg" in panel.detail_label.text()

        # Le détail reste sur la photo sélectionnée en changeant de vue.
        for show_view in (
            panel._show_gallery_view,
            panel._show_timeline_view,
            panel._show_gps_view,
            panel._show_profile_view,
            panel._show_table_view,
        ):
            show_view()
            assert panel._selected_summary() == ("a.jpg", 1)
            assert "a.jpg" in panel.detail_label.text()

        # Tableau/Galerie → Frise et Carte GPS : b.jpg sélectionnée dans la Galerie.
        panel._show_gallery_view()
        gallery_selection = panel.gallery.selectionModel()
        gallery_selection.clearSelection()
        row = panel.model.row_of("b.jpg")
        assert row is not None
        reject_column = column_position(panel.model, "reject")
        gallery_selection.select(
            panel.proxy.mapFromSource(panel.model.index(row, reject_column)),
            QItemSelectionModel.Select,
        )
        assert panel._selected_paths() == ["b.jpg"]
        assert panel.table.selected_paths() == ["b.jpg"]
        assert panel.timeline.selected_paths() == ["b.jpg"]
        assert panel.gps_map.selected_paths() == ["b.jpg"]
        assert "b.jpg" in panel.detail_label.text()

        # Photo sans GPS : sélection conservée, absente de la Carte GPS.
        self._select_rows(panel, "c.jpg")
        assert panel._selected_summary() == ("c.jpg", 1)
        assert panel.timeline.selected_paths() == ["c.jpg"]
        assert panel.gps_map.selected_paths() == []
        panel._show_gps_view()
        assert "c.jpg" in panel.detail_label.text()

        # Photo sans date : sélection conservée, absente de la Frise.
        self._select_rows(panel, "undated.jpg")
        assert panel._selected_summary() == ("undated.jpg", 1)
        assert panel.timeline.selected_paths() == []
        assert panel.gps_map.selected_paths() == ["undated.jpg"]
        panel._show_timeline_view()
        assert "undated.jpg" in panel.detail_label.text()

        # Multi-sélection partagée : dernière photo ajoutée = photo principale.
        self._select_rows(panel, "a.jpg", "b.jpg")
        assert panel._selected_paths() == ["a.jpg", "b.jpg"]
        assert panel._selected_summary() == ("b.jpg", 2)
        assert set(panel.timeline.selected_paths()) == {"a.jpg", "b.jpg"}
        assert set(panel.gps_map.selected_paths()) == {"a.jpg", "b.jpg"}
        assert "b.jpg" in panel.detail_label.text()
        assert "2 photographies sélectionnées" in panel.detail_label.text()

        # Frise → Tableau, Galerie, Carte GPS.
        index_b = next(
            index
            for index, entry in enumerate(panel.timeline._entries)
            if entry["path"] == "b.jpg"
        )
        panel.timeline.select_entry(index_b, additive=False)
        assert panel._selected_paths() == ["b.jpg"]
        assert panel.table.selected_paths() == ["b.jpg"]
        assert panel.gallery.selected_paths() == ["b.jpg"]
        assert panel.gps_map.selected_paths() == ["b.jpg"]
        assert "b.jpg" in panel.detail_label.text()

        # Carte GPS → Tableau, Galerie, Frise.
        assert panel.gps_map.select_path("a.jpg") is True
        assert panel._selected_paths() == ["a.jpg"]
        assert panel.table.selected_paths() == ["a.jpg"]
        assert panel.gallery.selected_paths() == ["a.jpg"]
        assert panel.timeline.selected_paths() == ["a.jpg"]
        assert "a.jpg" in panel.detail_label.text()

    def test_shared_selection_preserved_across_filters_hide_rejected_and_reset(
        self, qtbot, tmp_path: Path
    ) -> None:
        panel, session, _coord = _create_panel(qtbot)
        _load_report(panel, session, self._shared_selection_report(tmp_path))
        self._select_rows(panel, "a.jpg", "b.jpg")
        assert panel._selected_paths() == ["a.jpg", "b.jpg"]
        assert panel._selected_summary() == ("b.jpg", 2)
        session.store.set_status(["a.jpg"], PhotoStatus.REJECTED)
        panel.model.set_status_codes({"a.jpg": PhotoStatus.REJECTED.value})

        # Filtre qui masque une partie de la sélection : sélection globale conservée.
        panel.filter_bar.search.setText("b.jpg")
        assert panel._selected_paths() == ["a.jpg", "b.jpg"]
        assert panel._selected_summary() == ("b.jpg", 2)
        assert "b.jpg" in panel.detail_label.text()
        assert panel.table.selected_paths() == ["b.jpg"]
        assert panel.gallery.selected_paths() == ["b.jpg"]
        assert panel.timeline.selected_paths() == ["b.jpg"]
        assert panel.gps_map.selected_paths() == ["b.jpg"]

        # Filtre qui masque la photo principale : le détail la conserve.
        panel.filter_bar.search.setText("a.jpg")
        assert panel._selected_paths() == ["a.jpg", "b.jpg"]
        assert panel._selected_summary() == ("b.jpg", 2)
        assert "b.jpg" in panel.detail_label.text()
        assert panel.table.selected_paths() == ["a.jpg"]
        assert panel.timeline.selected_paths() == ["a.jpg"]
        assert panel.gps_map.selected_paths() == ["a.jpg"]

        panel.filter_bar.search.clear()
        assert panel.table.selected_paths() == ["a.jpg", "b.jpg"]
        assert panel.gallery.selected_paths() == ["a.jpg", "b.jpg"]
        assert panel.timeline.selected_paths() == ["a.jpg", "b.jpg"]
        assert panel.gps_map.selected_paths() == ["a.jpg", "b.jpg"]

        # « Masquer rejetées » dans la Frise : sous-ensemble affiché seulement.
        panel.timeline.hide_rejected_check.setChecked(True)
        assert panel.timeline.selected_paths() == ["b.jpg"]
        assert panel._selected_paths() == ["a.jpg", "b.jpg"]
        assert panel._selected_summary() == ("b.jpg", 2)
        panel.timeline.hide_rejected_check.setChecked(False)
        assert panel.timeline.selected_paths() == ["a.jpg", "b.jpg"]

        # Reset : sélection globale et vues vidées, détail revenu au message vide.
        panel.reset()
        assert panel._selected_paths() == []
        assert panel._selected_summary() == (None, 0)
        assert panel.table.selectionModel().selectedRows() == []
        assert panel.timeline.selected_paths() == []
        assert panel.gps_map.selected_paths() == []
        assert panel.detail_label.text() == EMPTY_MESSAGE

    def test_keyboard_shift_arrow_selection_extends_without_anchor_reset(
        self, qtbot, tmp_path: Path, qt_app
    ) -> None:
        panel, session, _coord = _create_panel(qtbot)
        _load_report(panel, session, self._keyboard_selection_report(tmp_path))
        panel.resize(1000, 600)
        qt_app.processEvents()
        table = panel.table
        rect = table.visualRect(
            panel.proxy.index(0, column_position(panel.model, "file"))
        )
        QTest.mouseClick(table.viewport(), Qt.LeftButton, Qt.NoModifier, rect.center())
        qt_app.processEvents()
        expected = ["a.jpg", "b.jpg", "c.jpg", "d.jpg", "e.jpg", "f.jpg"]
        assert table.selected_paths() == expected[:1]
        assert table.currentIndex().row() == 0

        # La resynchronisation partagée ne doit pas ramener l'index courant
        # sur la première ligne sélectionnée à chaque Shift+Bas.
        for count in range(2, 6):
            QTest.keyClick(table, Qt.Key_Down, Qt.ShiftModifier)
            qt_app.processEvents()
            assert table.selected_paths() == expected[:count]
            assert table.currentIndex().row() == count - 1
            assert panel.gallery.selected_paths() == expected[:count]
            assert panel._selected_summary() == (expected[count - 1], count)

        for count in (4, 3, 2):
            QTest.keyClick(table, Qt.Key_Up, Qt.ShiftModifier)
            qt_app.processEvents()
            assert table.selected_paths() == expected[:count]
            assert table.currentIndex().row() == count - 1
            assert panel.gallery.selected_paths() == expected[:count]

        # La sélection programmatique (navigation, filtres) continue de
        # positionner l'index courant dans le tableau et la galerie.
        panel._select_paths_in_views(["d.jpg"])
        assert table.selected_paths() == ["d.jpg"]
        assert table.currentIndex().row() == 3
        assert panel.gallery.currentIndex().row() == 3

    def test_detail_panel_override_and_subclass_priority(
        self, qtbot, tmp_path: Path, monkeypatch
    ) -> None:
        override_paths: list[str] | None = None
        panel, session, _coord = _create_panel(
            qtbot, selected_paths_override=lambda: override_paths
        )
        base_report = _build_default_report(tmp_path)
        profile_note = replace(
            make_finding(
                "capture_span",
                Severity.ATTENTION,
                ("a.jpg", "b.jpg"),
                scope=Scope.DATASET,
                message="Plage horaire",
            ),
            recommendation="Vérifier l'horloge.",
        )
        report = replace(base_report, findings=base_report.findings + (profile_note,))
        _load_report(panel, session, report)

        override_paths = ["b.jpg", "a.jpg"]
        panel._update_detail()
        assert "b.jpg" in panel.detail_label.text()
        assert "2 photographies sélectionnées" in panel.detail_label.text()
        assert "Profil dataset" not in panel.detail_label.text()

        override_paths = []
        panel._update_detail()
        assert panel.detail_label.text() == EMPTY_MESSAGE

        # Priorité d'une sous-classe redéfinissant _selected_paths sur selected_paths_override
        class _SubPanel(ResultsPanel):
            def _selected_paths(self) -> list[str]:
                return ["a.jpg"]

        captured: list[dict] = []

        def fake_detail_html(path, photo, findings, groups, **kw):
            captured.append({"path": path, "photo": photo, **kw})
            return f"<b>{path}</b>"

        monkeypatch.setattr(results_panel_module, "build_detail_html", fake_detail_html)
        sub_panel, sub_session, _ = _create_panel(
            qtbot,
            selected_paths_override=lambda: ["b.jpg"],
            panel_cls=_SubPanel,
        )
        _load_report(sub_panel, sub_session, report)
        sub_panel._update_detail()

        assert sub_panel.detail_label.text() == "<b>a.jpg</b>"
        assert len(captured) == 1
        assert captured[0]["path"] == "a.jpg"
        assert captured[0]["selected_count"] == 1
        assert "has_profile_notes" not in captured[0]
        assert captured[0]["status_code"] == PhotoStatus.TO_REVIEW.value

    def test_model_toggle_and_timeline_rejection_update_store_and_lock_unusable(
        self, panel_env
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)

        panel.model.rejectionToggled.emit("a.jpg", True)
        assert session.store.status_of("a.jpg") == PhotoStatus.REJECTED

        panel.model.rejectionToggled.emit("a.jpg", False)
        assert session.store.status_of("a.jpg") == PhotoStatus.TO_REVIEW

        # Non exploitable : reste verrouillé et resynchronise le modèle
        panel.model.rejectionToggled.emit("broken.jpg", True)
        assert session.store.status_of("broken.jpg") == PhotoStatus.UNUSABLE
        assert panel.model.status_code("broken.jpg") == PhotoStatus.UNUSABLE.value

        # Rejet par lot demandé depuis la frise
        panel.timeline.rejectionRequested.emit(["a.jpg", "b.jpg", "broken.jpg"], True)
        assert session.store.status_of("a.jpg") == PhotoStatus.REJECTED
        assert session.store.status_of("b.jpg") == PhotoStatus.REJECTED
        assert session.store.status_of("broken.jpg") == PhotoStatus.UNUSABLE
        assert panel.model.status_code("a.jpg") == PhotoStatus.REJECTED.value
        assert panel.model.status_code("b.jpg") == PhotoStatus.REJECTED.value

        # Sans store : pas d'erreur
        session.store = None
        panel._on_model_rejection_toggled("a.jpg", False)

    def test_reject_all_and_reject_filtered_buttons_with_confirmation(
        self, panel_env, monkeypatch
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)

        prompts: list[tuple[str, str]] = []
        answer = QMessageBox.No

        def fake_question(_parent, title, text):
            prompts.append((title, text))
            return answer

        monkeypatch.setattr(results_panel_module.QMessageBox, "question", fake_question)

        # Clic "Rejeter toutes les photos" -> refus (No)
        panel.reject_all_button.click()
        assert len(prompts) == 1
        assert "original(s)" not in prompts[0][1]
        assert session.store.status_of("a.jpg") == PhotoStatus.TO_REVIEW
        assert session.store.status_of("b.jpg") == PhotoStatus.TO_REVIEW

        # Filtre texte sur "a.jpg" puis clic "Rejeter la vue filtrée"
        panel.filter_bar.search.setText("a.jpg")
        assert panel.proxy.rowCount() == 1
        assert panel.view_count_label.text() == "1 sur 3 photographies"
        assert panel.reject_filtered_button.text() == "Rejeter la vue filtrée (1)"
        panel.reject_filtered_button.click()
        assert session.store.status_of("a.jpg") == PhotoStatus.REJECTED
        assert session.store.status_of("b.jpg") == PhotoStatus.TO_REVIEW
        panel.filter_bar.search.clear()

        # Avec doublon résolu et confirmation Yes : mention des originaux dans le message
        plan = DuplicatePlan(groups=(DuplicateGroupPlan(keeper="a.jpg", copies=("b.jpg",)),))
        _load_report(panel, session, report, duplicate_plan=plan)
        answer = QMessageBox.Yes
        panel.reject_all_button.click()
        assert "Cela inclut les 1 original(s) des groupes de doublons." in prompts[-1][1]
        assert session.store.status_of("a.jpg") == PhotoStatus.REJECTED
        assert session.store.status_of("broken.jpg") == PhotoStatus.UNUSABLE

    def test_apply_duplicate_plan_requires_store(self, panel_env, monkeypatch) -> None:
        panel, _session, _coord, _report = panel_env
        calls: list[tuple] = []
        monkeypatch.setattr(
            results_panel_module,
            "apply_duplicates_to_views",
            lambda *args: calls.append(args),
        )
        plan = DuplicatePlan(groups=(DuplicateGroupPlan(keeper="a.jpg", copies=("b.jpg",)),))

        panel.apply_duplicate_plan(plan)
        assert calls == []

    def test_duplicate_and_preparation_locks_and_clear_preserves_duplicates(
        self, panel_env, monkeypatch
    ) -> None:
        panel, session, coord, report = panel_env
        plan = DuplicatePlan(groups=(DuplicateGroupPlan(keeper="a.jpg", copies=("b.jpg",)),))
        _load_report(panel, session, report, duplicate_plan=plan)

        summaries: list[str] = []
        panel.status_summary_changed.connect(summaries.append)
        panel.refresh_status_counts()
        assert (
            "<span style='color:#ef4444; font-weight:bold;'>"
            "Rejetées : 1 (dont doublons : 1)</span>"
        ) in summaries[-1]

        # Vue duplicate_exact résolue : rejet en lot verrouillé
        idx = panel.filter_bar.rule.findData("duplicate_exact")
        panel.filter_bar.rule.setCurrentIndex(idx)
        assert panel.proxy.rejections_locked is True
        assert panel.reject_filtered_button.text() == "Rejeter la vue filtrée (0)"
        assert panel.reject_filtered_button.isEnabled() is False
        assert "Vue des originaux de doublons résolus" in panel.reject_filtered_button.toolTip()
        panel.set_decision_controls_enabled(True)
        assert panel.reject_all_button.isEnabled() is True
        assert panel.clear_rejections_button.isEnabled() is True
        assert panel.reject_filtered_button.isEnabled() is False
        panel._reject_filtered()
        assert session.store.status_of("a.jpg") == PhotoStatus.KEPT

        # Retour vue complète : déverrouillage
        panel.filter_bar.rule.setCurrentIndex(0)
        assert panel.proxy.rejections_locked is False
        assert panel.reject_filtered_button.isEnabled() is True
        assert panel.reject_filtered_button.toolTip() == ""

        # Verrouillage pendant préparation (avec monkeypatch pour restauration garantie)
        monkeypatch.setattr(coord, "_active_task", WorkerTask.PREPARATION)
        panel._refresh_view_count()
        assert panel.reject_filtered_button.isEnabled() is False

        monkeypatch.setattr(
            results_panel_module.QMessageBox,
            "question",
            lambda *a, **kw: pytest.fail("pas de confirmation pendant préparation"),
        )
        panel.model.set_status_codes({"a.jpg": PhotoStatus.REJECTED.value})
        panel.model.rejectionToggled.emit("a.jpg", True)
        assert session.store.status_of("a.jpg") == PhotoStatus.KEPT
        assert panel.model.status_code("a.jpg") == PhotoStatus.KEPT.value

        panel._set_rejection(["a.jpg"], True)
        panel._reject_all()
        panel._reject_filtered()
        assert session.store.status_of("a.jpg") == PhotoStatus.KEPT

        # Fin de préparation : Effacer les rejets ne restaure pas b.jpg (doublon)
        monkeypatch.setattr(coord, "_active_task", WorkerTask.IDLE)
        panel._set_rejection(["a.jpg"], True)
        panel.clear_rejections_button.click()
        assert session.store.status_of("a.jpg") == PhotoStatus.TO_REVIEW
        assert panel.model.status_code("a.jpg") == PhotoStatus.TO_REVIEW.value
        assert session.store.status_of("b.jpg") == PhotoStatus.REJECTED

        # reset_duplicate_filters réaffiche la copie masquée et déverrouille le proxy
        panel.filter_bar.rule.setCurrentIndex(idx)
        assert panel.proxy.rejections_locked is True
        # Le verrou dépend de la vue duplicate_exact : revenir à « tous » avant
        # de réinitialiser, comme le fait ResultsPanel.reset().
        panel.filter_bar.reset_filters()
        panel.reset_duplicate_filters()
        assert panel.proxy.rejections_locked is False
        assert panel.proxy.rowCount() == 3

    def test_dashboard_format_toggle_filter_bar_and_group_chip(
        self, panel_env, monkeypatch
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)

        # Clic sur un format depuis la vue Galerie : conserve la Galerie et filtre
        panel.gallery_view_button.click()
        panel.apply_global_group_filter("format", "PNG", "PNG")
        assert panel.proxy.group_filter == ("format", "PNG")
        assert panel.group_chip.text() == "Format : PNG  \u2715"
        assert not panel.group_chip.isHidden()
        assert panel.view_stack.currentWidget() is panel.gallery
        assert panel._filtered_paths() == ["b.jpg"]

        # Deuxième clic sur le même format : retire le filtre
        panel.apply_global_group_filter("format", "PNG", "PNG")
        assert panel.proxy.group_filter is None
        assert panel.group_chip.isHidden()
        assert len(panel._filtered_paths()) == 3

        # Clic sur un format depuis la vue Profil : bascule vers le Tableau
        panel.profile_view_button.click()
        panel.apply_global_group_filter("format", "PNG", "PNG")
        assert panel.view_stack.currentWidget() is panel.table
        assert panel._filtered_paths() == ["b.jpg"]

        panel.group_chip.click()
        assert panel.proxy.group_filter is None
        assert panel.group_chip.isHidden()

        key = group_key(
            session.photos_by_path["a.jpg"], "camera", DEFAULT_FOCAL_ROUNDING_MM
        )
        panel.profile_view.group_requested.emit("camera", key, "Canon EOS R5")
        assert panel.view_stack.currentWidget() is panel.table
        assert panel.group_chip.text() == (
            f"{KIND_FILTER_LABELS['camera']} : Canon EOS R5  \u2715"
        )
        assert panel._filtered_paths() == ["a.jpg"]
        panel.group_chip.click()

        # Câblage des filtres combo de la barre de filtres vers le proxy
        filter_calls: list[tuple[str, object]] = []
        orig_set_filter = panel.proxy.set_filter

        def record_filter(name, value) -> None:
            filter_calls.append((name, value))
            orig_set_filter(name, value)

        monkeypatch.setattr(panel.proxy, "set_filter", record_filter)
        assert panel.filter_bar.gps.count() >= 2
        panel.filter_bar.gps.setCurrentIndex(1)
        assert ("gps_filter", panel.filter_bar.gps.currentData() or "") in filter_calls

    def test_apply_preparation_summary_initial_resume_and_reset(
        self, panel_env
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)

        # 1) Exécution initiale (is_resume=False) : aucune resync store, filtrage overrides
        op_rej = replace(
            make_operation("a.jpg", status="Rejected"),
            destination_relative_path="_Rejected/a.jpg",
            operation_result="moved",
        )
        op_acc = replace(
            make_operation("b.jpg", status="Accepted"),
            destination_relative_path="Site_01.jpg",
            operation_result="renamed",
        )
        op_skip = replace(
            make_operation("c.jpg", status="Accepted"),
            destination_relative_path="c.jpg",
            operation_result="skipped_already_done",
        )
        op_fail = replace(
            make_operation("d.jpg", status="Accepted"),
            destination_relative_path="d_out.jpg",
            operation_result="failed_io",
        )
        op_empty_dest = replace(
            make_operation("e.jpg", status="Accepted"),
            destination_relative_path="",
            operation_result="renamed",
        )
        initial_summary = make_preparation_summary(
            is_resume=False,
            operations=(op_rej, op_acc, op_skip, op_fail, op_empty_dest),
        )
        panel.apply_preparation_summary(initial_summary)

        assert session.store.status_of("a.jpg") == PhotoStatus.TO_REVIEW
        assert session.store.status_of("b.jpg") == PhotoStatus.TO_REVIEW
        assert panel.gallery._path_overrides == {
            "a.jpg": "_Rejected/a.jpg",
            "b.jpg": "Site_01.jpg",
            "c.jpg": "c.jpg",
        }
        assert panel.table._path_overrides == panel.gallery._path_overrides

        # 2) Reprise (is_resume=True) : resynchronise store + modèle, ignore inconnues/Unreadable
        op_unreadable = replace(
            make_operation("broken.jpg", status="Unreadable"),
            destination_relative_path="_Rejected/Unreadable/broken.jpg",
            operation_result="moved",
        )
        op_unknown = replace(
            make_operation("unknown.jpg", status="Rejected"),
            destination_relative_path="_Rejected/unknown.jpg",
            operation_result="moved",
        )
        resume_summary = make_preparation_summary(
            is_resume=True,
            operations=(op_rej, op_acc, op_unreadable, op_unknown),
        )
        panel.apply_preparation_summary(resume_summary)

        assert session.store.status_of("a.jpg") == PhotoStatus.REJECTED
        assert panel.model.status_code("a.jpg") == PhotoStatus.REJECTED.value
        assert session.store.status_of("b.jpg") == PhotoStatus.KEPT
        assert panel.model.status_code("b.jpg") == PhotoStatus.KEPT.value
        assert session.store.status_of("broken.jpg") == PhotoStatus.UNUSABLE
        assert panel.gallery._path_overrides == {
            "a.jpg": "_Rejected/a.jpg",
            "b.jpg": "Site_01.jpg",
            "broken.jpg": "_Rejected/Unreadable/broken.jpg",
            "unknown.jpg": "_Rejected/unknown.jpg",
        }
        assert panel.table._path_overrides == panel.gallery._path_overrides

        # 3) Réinitialisation complète
        panel.filter_bar.search.setText("a.jpg")
        panel._apply_group_filter("camera", "any", "Any")
        idx0 = panel.proxy.index(0, column_position(panel.model, "file"))
        panel.table.selectionModel().select(
            idx0, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows
        )
        panel.reset()

        assert panel.isHidden() is True
        assert panel.model.rowCount() == 0
        assert panel.gallery._path_overrides == {}
        assert panel.table._path_overrides == {}
        assert panel.proxy.group_filter is None
        assert panel.proxy.rejections_locked is False
        assert panel.group_chip.isHidden() is True
        assert panel.filter_bar.search.text() == ""
        assert panel.detail_label.text() == EMPTY_MESSAGE
        assert panel._profile_groups == {}
        assert not hasattr(panel, "_has_profile_notes")
        assert not hasattr(panel, "dashboard")

    def test_gallery_selection_connected_once_and_status_message_arity(
        self, panel_env, monkeypatch
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)

        # Un seul branchement de selectionChanged : un clic rafraîchit le détail une fois.
        detail_calls: list[bool] = []
        monkeypatch.setattr(panel, "_update_detail", lambda: detail_calls.append(True))
        panel.gallery.selectionChanged.emit(["a.jpg"])
        assert len(detail_calls) == 1

        # Signal harmonisé (str, object) ; le message GPS arrive avec tooltip None.
        messages: list[tuple[str, object]] = []
        panel.status_message.connect(
            lambda message, tooltip: messages.append((message, tooltip))
        )
        panel.gps_map.statusMessage.emit("Carte GPS exportée : demo.png")
        assert messages == [("Carte GPS exportée : demo.png", None)]


class TestDetailPanelSplitter:
    @staticmethod
    def _show_at(panel, qt_app, width: int = 1600) -> QSplitter:
        panel.show()
        panel.resize(width, 720)
        for _ in range(3):
            qt_app.processEvents()
        return panel.detail_splitter

    @staticmethod
    def _max_detail_from(available: int) -> int:
        return max(260, min(int(available * 0.45), available - 420))

    @classmethod
    def _max_detail(cls, splitter: QSplitter) -> int:
        return cls._max_detail_from(splitter.width() - splitter.handleWidth())

    def test_structure_default_ratio_and_limits(self, panel_env, qt_app) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)
        splitter = self._show_at(panel, qt_app)

        assert isinstance(splitter, QSplitter)
        assert splitter.orientation() == Qt.Horizontal
        assert splitter.childrenCollapsible() is False
        assert splitter.handleWidth() == 6
        assert splitter.count() == 2
        assert splitter.widget(0) is panel.view_stack
        assert splitter.widget(1) is panel.detail_scroll
        view_stack = cast(QStackedWidget, panel.view_stack)
        detail_scroll = cast(QScrollArea, panel.detail_scroll)
        assert view_stack.minimumWidth() == 420
        assert detail_scroll.minimumWidth() == 260
        assert detail_scroll.horizontalScrollBarPolicy() == Qt.ScrollBarAlwaysOff
        assert detail_scroll.widget() is panel.detail_label
        detail_label = cast(QLabel, panel.detail_label)
        assert detail_label.wordWrap() is True
        assert detail_label.openExternalLinks() is False
        assert bool(detail_label.textInteractionFlags() & Qt.LinksAccessibleByMouse)
        assert bool(detail_label.textInteractionFlags() & Qt.TextSelectableByMouse)

        available = splitter.width() - splitter.handleWidth()
        sizes = splitter.sizes()
        assert sum(sizes) == available
        # Répartition par défaut conservée : 3:1 (détail ~25 %).
        assert sizes[1] == pytest.approx(available * 0.25, abs=2)
        assert sizes[0] >= 420
        assert sizes[1] >= 260
        assert detail_scroll.maximumWidth() == self._max_detail(splitter)

    def test_mouse_drag_and_limits(self, panel_env, qt_app) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)
        splitter = self._show_at(panel, qt_app)
        available = splitter.width() - splitter.handleWidth()
        before = splitter.sizes()

        # Glisser réel : déplacer la poignée vers la gauche élargit le détail.
        handle = splitter.handle(1)
        start = handle.rect().center()
        target = start + QPoint(-80, 0)
        QTest.mousePress(handle, Qt.LeftButton, Qt.NoModifier, start)
        QTest.mouseMove(handle, target)
        qt_app.processEvents()
        QTest.mouseRelease(handle, Qt.LeftButton, Qt.NoModifier, target)
        qt_app.processEvents()
        after = splitter.sizes()
        assert after[1] > before[1]
        assert after[0] < before[0]
        assert after[1] <= self._max_detail(splitter)
        assert after[0] >= 420

        # Poignée poussée à gauche : plafond du détail (~45 %).
        splitter.moveSplitter(0, 1)
        qt_app.processEvents()
        sizes = splitter.sizes()
        assert sizes[1] == self._max_detail(splitter)
        assert sizes[0] == available - sizes[1]
        assert sizes[0] >= 420
        assert panel.detail_scroll.width() == sizes[1]

        # Poignée poussée à droite : plancher du détail (260 px).
        splitter.moveSplitter(splitter.width(), 1)
        qt_app.processEvents()
        sizes = splitter.sizes()
        assert sizes[1] == 260
        assert sizes[0] == available - 260
        assert sizes[0] >= 420
        assert panel.detail_scroll.width() == 260

        # Plafond dynamique : agrandir la fenêtre relève la limite…
        panel.resize(1800, 720)
        for _ in range(3):
            qt_app.processEvents()
        available_wide = splitter.width() - splitter.handleWidth()
        max_wide = self._max_detail(splitter)
        assert max_wide > self._max_detail_from(available)
        splitter.moveSplitter(0, 1)
        qt_app.processEvents()
        assert splitter.sizes()[1] == max_wide
        assert splitter.sizes()[0] == available_wide - max_wide

        # … et la réduire ramène une largeur trop grande sous le nouveau plafond.
        panel.resize(1500, 720)
        for _ in range(3):
            qt_app.processEvents()
        sizes = splitter.sizes()
        assert panel.detail_scroll.maximumWidth() == self._max_detail(splitter)
        assert sizes[1] <= self._max_detail(splitter)
        assert sizes[0] >= 420

    def test_width_preserved_across_views_and_reset(
        self, panel_env, qt_app
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)
        splitter = self._show_at(panel, qt_app)
        available = splitter.width() - splitter.handleWidth()
        splitter.moveSplitter(available - 480, 1)
        qt_app.processEvents()
        assert panel.detail_scroll.width() == 480

        for show_view, expected in (
            (panel._show_gallery_view, panel.gallery),
            (panel._show_timeline_view, panel.timeline),
            (panel._show_gps_view, panel.gps_map),
            (panel._show_profile_view, panel.profile_view),
            (panel._show_table_view, panel.table),
        ):
            show_view()
            qt_app.processEvents()
            assert panel.view_stack.currentWidget() is expected
            if expected is panel.profile_view:
                assert panel.detail_collapsed is True
                assert panel.detail_scroll.isHidden() is True
                assert panel.detail_toggle_button.isEnabled() is False
                assert splitter.minimumWidth() == 420
            else:
                assert panel.detail_collapsed is False
                assert panel.detail_scroll.isHidden() is False
                assert panel.detail_toggle_button.isEnabled() is True
                assert splitter.minimumWidth() == 686
                assert panel.detail_scroll.width() == 480

        panel.reset()
        _load_report(panel, session, report)
        for _ in range(3):
            qt_app.processEvents()
        assert panel.detail_scroll.width() == 480

    def test_toggle_button_collapses_and_expands_detail(
        self, panel_env, qt_app
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)
        splitter = self._show_at(panel, qt_app)
        button = panel.detail_toggle_button
        assert panel.detail_collapsed is False
        assert not panel.detail_scroll.isHidden()
        assert button.isVisible()
        assert button.width() == 22
        assert button.collapsed is False
        assert button.toolTip() == "Replier le panneau de détail"
        assert button.accessibleName() == "Replier le panneau de détail"

        # Largeur personnalisée puis repli complet vers la droite.
        available = splitter.width() - splitter.handleWidth()
        splitter.moveSplitter(available - 420, 1)
        qt_app.processEvents()
        assert panel.detail_scroll.width() == 420
        button.click()
        qt_app.processEvents()
        assert panel.detail_collapsed is True
        assert panel.detail_scroll.isHidden() is True
        assert splitter.minimumWidth() == 420
        assert splitter.handle(1).isVisible() is False
        assert panel.view_stack.width() == splitter.width()
        assert button.isVisible()
        assert button.collapsed is True
        assert button.toolTip() == "Déplier le panneau de détail"

        # Dépli : largeur mémorisée restaurée dans les limites.
        button.click()
        qt_app.processEvents()
        assert panel.detail_collapsed is False
        assert not panel.detail_scroll.isHidden()
        assert splitter.minimumWidth() == 686
        assert splitter.handle(1).isVisible() is True
        assert panel.detail_scroll.width() == 420
        assert button.collapsed is False
        assert button.toolTip() == "Replier le panneau de détail"
        sizes = splitter.sizes()
        assert sizes[0] >= 420
        assert sizes[1] <= self._max_detail(splitter)

    def test_collapsed_restore_clamped_after_resize(
        self, panel_env, qt_app
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)
        splitter = self._show_at(panel, qt_app, 2000)
        button = panel.detail_toggle_button
        splitter.moveSplitter(0, 1)
        qt_app.processEvents()
        saved = splitter.sizes()[1]
        assert saved == self._max_detail(splitter)

        button.click()
        qt_app.processEvents()
        assert panel.detail_collapsed is True

        # Pendant le repli, un redimensionnement laisse les vues pleine largeur.
        panel.resize(1500, 720)
        for _ in range(3):
            qt_app.processEvents()
        assert panel.detail_scroll.isHidden() is True
        assert panel.view_stack.width() == splitter.width()
        assert splitter.handle(1).isVisible() is False

        button.click()
        qt_app.processEvents()
        new_max = self._max_detail(splitter)
        assert new_max < saved
        assert panel.detail_scroll.width() == new_max
        assert splitter.sizes()[0] >= 420

    def test_collapsed_state_preserved_across_views_and_reset(
        self, panel_env, qt_app
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)
        splitter = self._show_at(panel, qt_app)
        available = splitter.width() - splitter.handleWidth()
        splitter.moveSplitter(available - 460, 1)
        qt_app.processEvents()
        assert panel.detail_scroll.width() == 460
        panel.detail_toggle_button.click()
        qt_app.processEvents()
        assert panel.detail_collapsed is True

        for show_view, expected_enabled in (
            (panel._show_gallery_view, True),
            (panel._show_timeline_view, True),
            (panel._show_gps_view, True),
            (panel._show_profile_view, False),
            (panel._show_table_view, True),
        ):
            show_view()
            qt_app.processEvents()
            assert panel.detail_collapsed is True
            assert panel.detail_scroll.isHidden() is True
            assert panel.detail_toggle_button.isVisible()
            assert panel.detail_toggle_button.isEnabled() is expected_enabled

        panel.reset()
        _load_report(panel, session, report)
        for _ in range(3):
            qt_app.processEvents()
        assert panel.detail_collapsed is True
        assert panel.detail_scroll.isHidden() is True
        assert panel.detail_toggle_button.isVisible()

        panel.detail_toggle_button.click()
        qt_app.processEvents()
        assert panel.detail_collapsed is False
        assert panel.detail_scroll.width() == 460

    def test_profile_forces_collapse_and_restores_previous_state_and_content(
        self, panel_env, qt_app
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)
        splitter = self._show_at(panel, qt_app)
        available = splitter.width() - splitter.handleWidth()
        splitter.moveSplitter(available - 440, 1)
        qt_app.processEvents()

        panel._select_paths_in_views(["a.jpg"])
        assert "a.jpg" in panel.detail_label.text()

        # Entrée dans Profil : repli forcé, bouton verrouillé, contenu intact.
        panel._show_profile_view()
        qt_app.processEvents()
        assert panel.detail_collapsed is True
        assert panel.detail_scroll.isHidden() is True
        assert splitter.minimumWidth() == 420
        assert panel.detail_toggle_button.isEnabled() is False
        assert panel.detail_toggle_button.cursor().shape() == Qt.ArrowCursor
        assert (
            panel.detail_toggle_button.toolTip()
            == "Le panneau de détail est masqué dans la vue « Profil dataset »."
        )
        assert "a.jpg" in panel.detail_label.text()
        panel._toggle_detail_collapsed()
        assert panel.detail_scroll.isHidden() is True

        # Retour vers Tableau : largeur, bouton et contenu restaurés.
        panel._show_table_view()
        qt_app.processEvents()
        assert panel.detail_collapsed is False
        assert panel.detail_scroll.isHidden() is False
        assert splitter.minimumWidth() == 686
        assert panel.detail_scroll.width() == 440
        assert panel.detail_toggle_button.isEnabled() is True
        assert panel.detail_toggle_button.cursor().shape() == Qt.PointingHandCursor
        assert panel.detail_toggle_button.toolTip() == "Replier le panneau de détail"
        assert "a.jpg" in panel.detail_label.text()

        # set_detail_collapsed(True) appelé pendant Profil est respecté au retour.
        panel._show_profile_view()
        panel.set_detail_collapsed(True)
        assert panel.detail_collapsed is True
        assert panel.detail_scroll.isHidden() is True
        panel._show_table_view()
        qt_app.processEvents()
        assert panel.detail_collapsed is True
        assert panel.detail_scroll.isHidden() is True
        assert panel.detail_toggle_button.isEnabled() is True
        assert panel.detail_toggle_button.toolTip() == "Déplier le panneau de détail"

    def test_detail_status_refreshes_on_data_changed_and_scroll_resets_on_new_photo(
        self, panel_env, monkeypatch
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)

        scroll_calls: list[int] = []
        scrollbar = panel.detail_scroll.verticalScrollBar()
        monkeypatch.setattr(scrollbar, "setValue", scroll_calls.append)

        panel._select_paths_in_views(["a.jpg"])
        assert "Conservée" in panel.detail_label.text()
        assert scroll_calls == [0]
        scroll_calls.clear()

        # Changer le statut de la photo affichée rafraîchit le détail sans reset scroll.
        panel._set_rejection(["a.jpg"], True)
        assert "Rejetée" in panel.detail_label.text()
        assert scroll_calls == []

        # Changer une autre ligne ne relance pas _update_detail().
        detail_calls: list[bool] = []
        orig_update_detail = panel._update_detail

        def tracked_update_detail() -> None:
            detail_calls.append(True)
            orig_update_detail()

        monkeypatch.setattr(panel, "_update_detail", tracked_update_detail)
        panel._set_rejection(["b.jpg"], True)
        assert detail_calls == []

        # Changer de photo remet le scroll vertical à 0.
        panel._select_paths_in_views(["b.jpg"])
        assert "b.jpg" in panel.detail_label.text()
        assert scroll_calls == [0]

        # Vider la sélection remet aussi le scroll vertical à 0.
        scroll_calls.clear()
        panel._select_paths_in_views([])
        assert panel.detail_label.text() == EMPTY_MESSAGE
        assert scroll_calls == [0]

    def test_splitter_exact_minimum_width_686_initializes_cleanly(
        self, qtbot, tmp_path: Path, monkeypatch
    ) -> None:
        panel, session, _coord = _create_panel(qtbot)
        _load_report(panel, session, _build_default_report(tmp_path))
        # finish_report() montre le panneau : le premier affichage initialise déjà
        # la répartition par défaut (ratio 25 %).
        assert panel._detail_sizes_initialized is True
        splitter = panel.detail_splitter
        recorded_sizes: list[list[int]] = []
        monkeypatch.setattr(splitter, "width", lambda: 686)
        monkeypatch.setattr(splitter, "setSizes", recorded_sizes.append)

        # Simule une première initialisation à la largeur minimale exacte (686 px).
        panel._detail_sizes_initialized = False
        panel._update_detail_limits()
        assert panel._detail_sizes_initialized is True
        assert recorded_sizes == [[420, 260]]

    def test_manual_collapse_defers_restore_when_temporarily_narrow(
        self, panel_env, qt_app, monkeypatch
    ) -> None:
        panel, session, _coord, report = panel_env
        _load_report(panel, session, report)
        splitter = self._show_at(panel, qt_app)
        available = splitter.width() - splitter.handleWidth()
        splitter.moveSplitter(available - 440, 1)
        qt_app.processEvents()

        panel.detail_toggle_button.click()
        qt_app.processEvents()
        assert splitter.minimumWidth() == 420
        assert panel.detail_scroll.isHidden() is True

        with monkeypatch.context() as mp:
            mp.setattr(splitter, "width", lambda: 500)
            panel.detail_toggle_button.click()
            assert panel.detail_collapsed is False
            assert panel.detail_scroll.isHidden() is False
            assert splitter.minimumWidth() == 686
            assert panel._detail_sizes_initialized is False

        panel._update_detail_limits()
        qt_app.processEvents()
        assert panel._detail_sizes_initialized is True
        assert panel.detail_scroll.width() == 440


class TestColumnDeclarationPanelConfiguration:
    def test_permuted_declaration_drives_sort_widths_delegate_and_gallery(
        self, qtbot, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        original = tuple(results_view_mod.COLUMNS)
        permuted = tuple(reversed(original))
        monkeypatch.setattr(results_view_mod, "COLUMNS", permuted)

        panel, session, _coord = _create_panel(qtbot)
        model = panel.model
        file_column = column_position(model, "file")
        reject_column = column_position(model, "reject")
        assert file_column != 1
        assert reject_column != 0

        # Tri initial sur « Fichier », largeurs et délégué sur les nouvelles positions.
        assert (
            panel.table.horizontalHeader().sortIndicatorSection() == file_column
        )
        assert panel.table.horizontalHeader().sortIndicatorOrder() == Qt.AscendingOrder
        for key, expected_width in (
            ("reject", 60), ("file", 190), ("datetime", 150),
        ):
            assert panel.table.columnWidth(column_position(model, key)) == expected_width
        assert isinstance(
            panel.table.itemDelegateForColumn(reject_column), RejectColumnDelegate
        )
        assert not isinstance(
            panel.table.itemDelegateForColumn(file_column), RejectColumnDelegate
        )
        assert panel.gallery.modelColumn() == reject_column
        assert [
            model.headerData(section, Qt.Horizontal, Qt.DisplayRole)
            for section in range(model.columnCount())
        ] == [column.label for column in permuted]

        # Après chargement, le tri initial reste bien celui de « Fichier ».
        _load_report(panel, session, _build_default_report(tmp_path))
        assert [
            panel.proxy.index(row, file_column).data(Qt.DisplayRole)
            for row in range(panel.proxy.rowCount())
        ] == ["a.jpg", "b.jpg", "broken.jpg"]

    def test_added_declared_column_is_configured_from_declaration(
        self, qtbot, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        added = TableColumn(
            "objectif",
            "Objectif",
            width=120,
            display=lambda _model, record, _status: record.lens_model or "—",
        )
        monkeypatch.setattr(
            results_view_mod, "COLUMNS", (added,) + results_view_mod.COLUMNS
        )

        panel, _session, _coord = _create_panel(qtbot)
        model = panel.model
        reject_column = column_position(model, "reject")
        file_column = column_position(model, "file")
        assert column_position(model, "objectif") == 0
        assert reject_column == 1
        assert panel.table.columnWidth(0) == 120
        assert panel.table.columnWidth(reject_column) == 60
        assert panel.table.columnWidth(file_column) == 190
        assert isinstance(
            panel.table.itemDelegateForColumn(reject_column), RejectColumnDelegate
        )
        assert (
            panel.table.horizontalHeader().sortIndicatorSection() == file_column
        )
        assert panel.gallery.modelColumn() == reject_column

    @pytest.mark.parametrize("removed_key", ["dimensions", "reject"])
    def test_removed_declared_column_leaves_panel_configuration_consistent(
        self,
        qtbot,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        removed_key: str,
    ) -> None:
        removed = tuple(
            column
            for column in results_view_mod.COLUMNS
            if column.key != removed_key
        )
        monkeypatch.setattr(results_view_mod, "COLUMNS", removed)

        panel, session, _coord = _create_panel(qtbot)
        model = panel.model
        assert model.column_index(removed_key) is None
        file_column = column_position(model, "file")
        reject_column = model.column_index("reject")
        assert (
            panel.table.horizontalHeader().sortIndicatorSection() == file_column
        )
        assert panel.table.columnWidth(file_column) == 190
        assert panel.table.columnWidth(
            column_position(model, "datetime")
        ) == 150
        if reject_column is not None:
            assert panel.table.columnWidth(reject_column) == 60
            assert isinstance(
                panel.table.itemDelegateForColumn(reject_column),
                RejectColumnDelegate,
            )
            assert panel.gallery.modelColumn() == reject_column
        else:
            assert not isinstance(
                panel.table.itemDelegateForColumn(file_column),
                RejectColumnDelegate,
            )
            assert 0 <= panel.gallery.modelColumn() < model.columnCount()

        _load_report(panel, session, _build_default_report(tmp_path))
        assert panel.proxy.rowCount() == 3
        assert [
            panel.proxy.index(row, file_column).data(Qt.DisplayRole)
            for row in range(panel.proxy.rowCount())
        ] == ["a.jpg", "b.jpg", "broken.jpg"]