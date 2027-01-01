"""Tests de la coquille Lot 4 : WorkflowNav, OutputsPanel et QStackedWidget 4 espaces."""
from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest
from PySide6.QtCore import QPoint, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFrame, QScrollArea, QWidget

from gui.outputs_panel import OutputsPanel
from gui.worker_runner import WorkerTask
from gui.workflow_nav import SPACE_TITLES, WorkflowNav, _StepButton
from gui.workflow_state import (
    PREPARATION_CANCELLED,
    PREPARATION_PREPARED,
    PREPARATION_PREPARED_WITH_ANOMALIES,
    build_workflow_ui_state,
)
from tests.conftest import FakeExifToolClient
from tests.factories import (
    make_operation,
    make_photo,
    make_preparation_summary,
    make_report,
)


def _as_step_button(button: object) -> _StepButton:
    """Restreint un bouton d'étape au type concret ``_StepButton``."""
    return cast(_StepButton, button)


def _install_report(window, dataset_dir: Path):
    report = make_report(
        source_path=dataset_dir,
        photos=(make_photo("a.jpg"), make_photo("b.jpg")),
        default_dataset_name="dataset",
    )
    window._analysis_finished(report)
    return report


def test_workflow_nav_initial_state_states_and_signals(qtbot) -> None:
    nav = WorkflowNav()
    qtbot.addWidget(nav)
    assert SPACE_TITLES == (
        "1. Analyse et vue globale",
        "2. Explorer et trier",
        "3. Appliquer les rejets et renommer",
        "4. Rapports et édition métadonnées",
    )
    assert tuple(button.text() for button in nav.step_buttons) == SPACE_TITLES
    assert len(nav.step_buttons) == 4
    assert [_as_step_button(button).arrow_head for button in nav.step_buttons] == [
        True,
        True,
        True,
        False,
    ]
    # Seule la flèche de l'espace courant (actif) est verte ; les autres sont grisées.
    assert [
        _as_step_button(button).arrow_color().name() for button in nav.step_buttons
    ] == ["#86efac", "#6b7280", "#6b7280", "#6b7280"]
    assert nav.source_step_button.isEnabled()
    assert not nav.explorer_step_button.isEnabled()
    assert not nav.prepare_step_button.isEnabled()
    assert not nav.outputs_step_button.isEnabled()
    assert "verrouillé" in nav.explorer_step_button.toolTip()
    assert nav.dataset_label.isHidden()
    assert not nav.no_dataset_label.isHidden()
    assert not nav.open_dataset_button.isEnabled()
    assert nav.dataset_state_label.text() == "Aucune analyse"
    assert nav.app_icon_label.objectName() == "appIcon"
    assert nav.app_icon_label.width() == 26
    assert nav.app_icon_label.height() == 26
    assert not nav.app_icon_label.pixmap().isNull()

    requested: list[int] = []
    nav.space_requested.connect(requested.append)
    nav.source_step_button.click()
    assert requested == [0]

    # Rapport actif : les 4 espaces deviennent accessibles, état « À trier ».
    state = build_workflow_ui_state(has_report=True, active_task_name="IDLE")
    nav.apply_workflow_state(state, dataset_available=False)
    assert nav.dataset_state_label.text() == "À trier"
    assert nav.dataset_label.isHidden()
    nav.apply_workflow_state(state, dataset_available=True)
    assert not nav.dataset_label.isHidden()
    assert nav.no_dataset_label.isHidden()
    assert nav.open_dataset_button.isEnabled()
    assert all(button.isEnabled() for button in nav.step_buttons)
    assert "disponible" in nav.explorer_step_button.toolTip()
    assert "actif" in nav.source_step_button.toolTip()
    assert nav.source_step_button.property("stepState") == "active"
    # Hors espace courant, l'étape 1 terminée est `done` (bordure verte) mais sa
    # flèche reste grisée ; l'espace courant actif a une flèche verte.
    nav.set_current_space(1)
    nav.apply_workflow_state(state, dataset_available=True)
    assert "terminé" in nav.source_step_button.toolTip()
    assert nav.source_step_button.property("stepState") == "done"
    assert _as_step_button(nav.source_step_button).arrow_color().name() == "#6b7280"
    assert nav.explorer_step_button.property("stepState") == "active"
    assert _as_step_button(nav.explorer_step_button).arrow_color().name() == "#86efac"
    nav.set_current_space(0)
    nav.apply_workflow_state(state, dataset_available=True)
    assert "actif" in nav.source_step_button.toolTip()
    assert nav.source_step_button.property("stepState") == "active"
    assert _as_step_button(nav.source_step_button).arrow_color().name() == "#86efac"
    assert _as_step_button(nav.explorer_step_button).arrow_color().name() == "#6b7280"
    nav.explorer_step_button.click()
    assert requested[-1] == 1

    for status, expected in (
        (PREPARATION_PREPARED, "Préparé"),
        (PREPARATION_PREPARED_WITH_ANOMALIES, "Préparé — anomalies"),
        (PREPARATION_CANCELLED, "À trier"),
    ):
        nav.apply_workflow_state(
            build_workflow_ui_state(has_report=True, preparation_status=status),
            dataset_available=True,
        )
        assert nav.dataset_state_label.text() == expected

    stale = build_workflow_ui_state(has_report=True, analysis_stale=True)
    nav.apply_workflow_state(stale, dataset_available=True)
    assert nav.dataset_state_label.text() == "Obsolète"
    assert "obsolète" in nav.explorer_step_button.toolTip().lower()

    busy = build_workflow_ui_state(has_report=True, active_task_name="EXIF")
    nav.apply_workflow_state(busy, dataset_available=True)
    assert nav.dataset_state_label.text() == "En cours"
    assert not nav.settings_button.isEnabled()
    assert "cours" in nav.settings_button.toolTip()
    nav.apply_workflow_state(state, dataset_available=True)
    assert nav.settings_button.isEnabled()


def test_step_arrows_green_only_for_active_space(qtbot) -> None:
    nav = WorkflowNav()
    qtbot.addWidget(nav)
    state = build_workflow_ui_state(has_report=True, active_task_name="IDLE")
    nav.apply_workflow_state(state, dataset_available=True)

    # Espace 1 actif : sa flèche est verte, les autres restent grisées.
    nav.set_current_space(1)
    nav.apply_workflow_state(state, dataset_available=True)
    assert [_as_step_button(button).arrow_color().name() for button in nav.step_buttons] == [
        "#6b7280",
        "#86efac",
        "#6b7280",
        "#6b7280",
    ]

    # Espace 2 actif : Explorer & Trier passe `done` (bordure verte) mais sa
    # flèche reste grisée ; la flèche de l'espace 2 devient verte.
    nav.set_current_space(2)
    nav.apply_workflow_state(state, dataset_available=True)
    assert nav.explorer_step_button.property("stepState") == "done"
    assert nav.prepare_step_button.property("stepState") == "active"
    assert [_as_step_button(button).arrow_color().name() for button in nav.step_buttons] == [
        "#6b7280",
        "#6b7280",
        "#86efac",
        "#6b7280",
    ]

    # Dernier espace actif : rectangle vert (sans tête), précédents grisés.
    nav.set_current_space(3)
    nav.apply_workflow_state(state, dataset_available=True)
    assert [_as_step_button(button).arrow_color().name() for button in nav.step_buttons] == [
        "#6b7280",
        "#6b7280",
        "#6b7280",
        "#86efac",
    ]

    # Retour à l'espace 0 après préparation : étapes 1 et 2 `done` (bordures
    # vertes) avec flèches grisées, seule la flèche active reste verte.
    nav.set_current_space(0)
    nav.apply_workflow_state(
        build_workflow_ui_state(
            has_report=True,
            preparation_status=PREPARATION_PREPARED,
        ),
        dataset_available=True,
    )
    assert [button.property("stepState") for button in nav.step_buttons] == [
        "active",
        "done",
        "done",
        "available",
    ]
    assert [_as_step_button(button).arrow_color().name() for button in nav.step_buttons] == [
        "#86efac",
        "#6b7280",
        "#6b7280",
        "#6b7280",
    ]


def test_outputs_panel_contains_two_independent_blocks(qtbot) -> None:
    report = QWidget()
    exif = QWidget()
    panel = OutputsPanel(report, exif)
    qtbot.addWidget(panel)
    assert panel.report_panel is report
    assert panel.exif_panel is exif
    assert not hasattr(panel, "metashape_panel")
    assert not hasattr(panel, "metashape_block")
    assert len(panel.blocks) == 2
    assert panel.exports_block is panel.blocks[0]
    assert panel.exif_block is panel.blocks[1]
    content = panel.scroll_area.widget()
    assert content is not None
    content_layout = content.layout()
    assert content_layout is not None
    assert content_layout.spacing() == 13
    assert content.isAncestorOf(report)
    assert content.isAncestorOf(exif)
    # Enveloppes sans titre ni phrase explicative : un seul widget (le panneau).
    for block, target in (
        (panel.exports_block, report),
        (panel.exif_block, exif),
    ):
        block_layout = block.layout()
        assert block_layout is not None
        assert block_layout.count() == 1
        item = block_layout.itemAt(0)
        assert item is not None
        assert item.widget() is target
        assert block_layout.spacing() == 0


def test_main_window_coquille_quatre_espaces_et_navigation(
    make_main_window,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    win.show()
    assert not isinstance(win.centralWidget(), QScrollArea)
    assert win.space_stack.count() == 4
    assert win.space_stack.currentIndex() == 0
    assert win.current_space == 0
    assert win.space_stack.widget(0) is win.source_space
    assert win.space_stack.widget(1) is win.explorer_space
    assert win.space_stack.widget(2) is win.preparation_space
    assert win.space_stack.widget(3) is win.outputs_panel
    assert win.stepper_buttons[0].text() == "1. Analyse et vue globale"
    assert win.source_space.isAncestorOf(win.source_panel)
    assert win.source_space.isAncestorOf(win.progress_panel)
    assert win.source_space.isAncestorOf(win.dashboard)
    assert win.dashboard.isHidden()
    assert win.explorer_space.isAncestorOf(win.explorer_scroll)
    assert win.explorer_scroll.widget() is win.explorer_content
    assert win.explorer_content.isAncestorOf(win.results_panel)
    assert win.preparation_space.isAncestorOf(win.preparation_scroll)
    assert win.preparation_scroll.widget() is win.preparation_content
    assert win.preparation_content.isAncestorOf(win.preparation_panel)
    assert win.preparation_content.isAncestorOf(win.metashape_panel)
    assert win.preparation_scroll.widgetResizable() is True
    assert win.preparation_scroll.horizontalScrollBarPolicy() == Qt.ScrollBarAlwaysOff
    assert win.preparation_scroll.verticalScrollBarPolicy() == Qt.ScrollBarAsNeeded
    assert win.outputs_panel.isAncestorOf(win.report_panel)
    assert win.outputs_panel.isAncestorOf(win.exif_panel)
    assert not win.outputs_panel.isAncestorOf(win.metashape_panel)
    prep_layout = win.preparation_content.layout()
    assert prep_layout.spacing() == 13
    ordered = [
        prep_layout.itemAt(index).widget()
        for index in range(3)
    ]
    assert ordered == [
        win.preparation_panel,
        win.metashape_panel,
        None,
    ]
    assert win.preparation_panel.prep_progress_row.minimumHeight() == 32
    assert win.preparation_panel.prep_progress_row.maximumHeight() == 32
    assert not win.results_panel.prepare_dataset_button.isEnabled()
    assert not win.open_dataset_button.isEnabled()
    assert win.dataset_state_label.text() == "Aucune analyse"
    assert not win.stepper_buttons[1].isEnabled()
    assert "verrouillé" in win.stepper_buttons[1].toolTip()

    _install_report(win, dataset_dir)
    assert win.space_stack.currentIndex() == 0
    assert win.stepper_buttons[0].property("stepState") == "active"
    assert win.dashboard.isVisible()
    assert not win.results_panel.isHidden()
    assert not win.dashboard.isHidden()
    assert win.dashboard.labels["total_files"].text() != "—"
    assert win.dataset_state_label.text() == "À trier"
    assert not win.header_dataset_label.isHidden()
    assert win.open_dataset_button.isEnabled()
    assert all(button.isEnabled() for button in win.stepper_buttons)
    assert win.results_panel.prepare_dataset_button.isEnabled()

    # CTA de la barre basse de ResultsPanel (le bouton d'export n'y figure plus).
    assert (
        win.results_panel.prepare_dataset_button.text()
        == "Passer aux rejets et au renommage →"
    )
    win.go_to_space(1)
    assert win.results_panel.isVisible()
    assert win.stepper_buttons[0].property("stepState") == "done"
    assert not hasattr(win.results_panel, "export_report_button")
    win.results_panel.prepare_dataset_button.click()
    assert win.space_stack.currentIndex() == 2
    assert win.preparation_panel.isVisible()
    assert win.metashape_panel.isVisible()
    assert not win.report_panel.isVisible()

    # Stepper direct.
    win.stepper_buttons[3].click()
    assert win.space_stack.currentIndex() == 3
    win.stepper_buttons[0].click()
    assert win.space_stack.currentIndex() == 0

    # Ouverture du dossier actif depuis le bandeau.
    opened: list[QUrl] = []

    def fake_open(url: QUrl) -> bool:
        opened.append(url)
        return True

    monkeypatch.setattr(QDesktopServices, "openUrl", fake_open)
    win.open_dataset_button.click()
    assert opened
    assert Path(opened[0].toLocalFile()) == dataset_dir

    # Reset : retour à l'espace Analyse et vue globale, espaces aval verrouillés.
    win._reset_analysis_state()
    assert win.space_stack.currentIndex() == 0
    assert win.stepper_buttons[0].property("stepState") == "active"
    assert win.dataset_state_label.text() == "Aucune analyse"
    assert not win.stepper_buttons[1].isEnabled()
    assert not win.open_dataset_button.isEnabled()
    assert win.header_dataset_label.isHidden()
    assert win.dashboard.isHidden()
    assert all(label.text() == "—" for label in win.dashboard.labels.values())


def test_results_bottom_bar_shows_reject_disk_hint_inline(
    make_main_window, dataset_dir: Path, qt_app
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_report(win, dataset_dir)
    win.show()
    win.go_to_space(1)
    qt_app.processEvents()
    panel = win.results_panel

    assert not hasattr(panel, "export_report_button")
    hint = panel.reject_disk_hint_label
    assert hint.text() == (
        "Les rejets ne sont appliqués sur le disque qu'à l’étape "
        "“3. Appliquer les rejets et renommer”."
    )
    assert "#9aa3b2" in hint.styleSheet()
    assert hint.contentsMargins().left() == 13
    assert hint.toolTip() == hint.text()
    actions = panel.layout().itemAt(panel.layout().count() - 1).layout()
    assert (
        actions.itemAt(0).widget(),
        actions.itemAt(1).widget(),
        actions.itemAt(2).widget(),
        actions.itemAt(3).widget(),
        actions.itemAt(4).widget(),
    ) == (
        panel.reject_all_button,
        panel.reject_filtered_button,
        panel.clear_rejections_button,
        hint,
        panel.prepare_dataset_button,
    )
    assert hint.isVisible()


def test_main_window_context_state_tracks_worker_and_outputs_cta(
    make_main_window, dataset_dir: Path
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    win.show()
    win.coordinator.busy_changed.emit(WorkerTask.ANALYSIS)
    assert win.dataset_state_label.text() == "En cours"
    assert not win.workflow_nav.settings_button.isEnabled()
    assert "cours" in win.workflow_nav.settings_button.toolTip()
    win.coordinator.busy_changed.emit(WorkerTask.IDLE)
    assert win.dataset_state_label.text() == "Aucune analyse"
    assert win.workflow_nav.settings_button.isEnabled()

    _install_report(win, dataset_dir)
    win.coordinator.busy_changed.emit(WorkerTask.EXIF)
    assert win.dataset_state_label.text() == "En cours"
    assert not win.results_panel.prepare_dataset_button.isEnabled()
    win.coordinator.busy_changed.emit(WorkerTask.IDLE)
    assert win.dataset_state_label.text() == "À trier"
    assert win.results_panel.prepare_dataset_button.isEnabled()

    win.preparation_panel.keep_names_checkbox.setChecked(True)
    summary = make_preparation_summary(
        source_path=dataset_dir,
        prep_dir=dataset_dir / "_prep",
        operations=(
            make_operation(
                "a.jpg",
                "Accepted",
                "skipped_already_done",
                destination_relative_path="a.jpg",
            ),
        ),
        is_cancelled=False,
    )
    win.preparation_panel._preparation_finished(summary)
    assert win.dataset_state_label.text() == "Préparé"
    assert not win.results_panel.prepare_dataset_button.isEnabled()
    assert "déjà effectuée" in win.results_panel.prepare_dataset_button.toolTip()
    assert "terminé" in win.stepper_buttons[2].toolTip().lower()

    win.go_to_space(1)
    win._mark_analysis_stale()
    assert win.dataset_state_label.text() == "Obsolète"
    assert win.current_space == 1
    assert win.results_panel.readonly_banner_label.isVisible()


def test_main_window_resize_1280x720_keeps_fenetre_responsive(
    make_main_window, dataset_dir: Path, qt_app
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_report(win, dataset_dir)
    for space in (1, 2, 3):
        win.go_to_space(space)
        win.resize(1280, 720)
        win.show()
        qt_app.processEvents()
        assert win.width() <= 1280
        assert win.height() <= 720
    win.close()


def test_explorer_step_green_only_after_opening_prepare_space(
    make_main_window, dataset_dir: Path
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_report(win, dataset_dir)
    win.show()
    assert win.current_space == 0
    assert win.stepper_buttons[1].property("stepState") == "available"

    # Visiter Explorer & Trier puis revenir n'active pas la surbrillance verte.
    win.go_to_space(1)
    assert win.stepper_buttons[1].property("stepState") == "active"
    win.go_to_space(0)
    assert win.stepper_buttons[1].property("stepState") == "available"

    # Ouvrir l'espace des rejets et du renommage marque Explorer & Trier comme terminé.
    win.go_to_space(2)
    assert win.stepper_buttons[1].property("stepState") == "done"
    assert win.stepper_buttons[2].property("stepState") == "active"
    win.go_to_space(0)
    assert win.stepper_buttons[1].property("stepState") == "done"
    win.go_to_space(1)
    assert win.stepper_buttons[1].property("stepState") == "active"
    win.go_to_space(0)
    assert win.stepper_buttons[1].property("stepState") == "done"

    # Un nouveau cycle d'analyse réinitialise l'état.
    win._reset_analysis_state()
    _install_report(win, dataset_dir)
    assert win.stepper_buttons[1].property("stepState") == "available"
    win.close()


def test_detail_splitter_drag_persists_across_spaces(
    make_main_window, dataset_dir: Path, qt_app
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_report(win, dataset_dir)
    win.resize(1280, 720)
    win.show()
    win.go_to_space(1)
    for _ in range(5):
        qt_app.processEvents()
    panel = win.results_panel
    splitter = panel.detail_splitter
    available = splitter.width() - splitter.handleWidth()
    initial = splitter.sizes()
    assert initial[1] == pytest.approx(available * 0.25, abs=2)
    assert initial[0] >= 420
    assert panel.detail_scroll.maximumWidth() == max(
        260, min(int(available * 0.45), available - 420)
    )

    handle = splitter.handle(1)
    start = handle.rect().center()
    target = start + QPoint(-60, 0)
    QTest.mousePress(handle, Qt.LeftButton, Qt.NoModifier, start)
    QTest.mouseMove(handle, target)
    qt_app.processEvents()
    QTest.mouseRelease(handle, Qt.LeftButton, Qt.NoModifier, target)
    qt_app.processEvents()
    resized = panel.detail_scroll.width()
    assert resized > initial[1]
    assert splitter.sizes()[0] >= 420

    win.go_to_space(0)
    qt_app.processEvents()
    win.go_to_space(1)
    qt_app.processEvents()
    assert panel.detail_scroll.width() == resized

    # Repli par le triangle, conservé après changement d'espace, puis dépli.
    panel.detail_toggle_button.click()
    qt_app.processEvents()
    assert panel.detail_collapsed is True
    assert panel.detail_scroll.isHidden() is True
    assert panel.view_stack.width() == splitter.width()
    win.go_to_space(0)
    qt_app.processEvents()
    win.go_to_space(1)
    qt_app.processEvents()
    assert panel.detail_collapsed is True
    assert panel.detail_scroll.isHidden() is True
    assert panel.detail_toggle_button.isVisible()
    panel.detail_toggle_button.click()
    qt_app.processEvents()
    assert panel.detail_collapsed is False
    assert panel.detail_scroll.width() == resized
    win.close()


def test_explorer_space_scroll_local_et_vues_non_tronquees(
    make_main_window, dataset_dir: Path, qt_app
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_report(win, dataset_dir)
    win.resize(1280, 600)
    win.show()
    win.go_to_space(1)
    for _ in range(5):
        qt_app.processEvents()
    scroll = win.explorer_scroll
    panel = win.results_panel

    # Scroll local à l'espace Explorer uniquement, vertical et sans barre horizontale.
    assert isinstance(scroll, QScrollArea)
    assert not isinstance(win.centralWidget(), QScrollArea)
    assert scroll.widgetResizable() is True
    assert scroll.frameShape() == QFrame.NoFrame
    assert scroll.horizontalScrollBarPolicy() == Qt.ScrollBarAlwaysOff
    assert scroll.verticalScrollBarPolicy() == Qt.ScrollBarAsNeeded
    bar = scroll.verticalScrollBar()
    assert bar.maximum() > 0
    assert scroll.horizontalScrollBar().maximum() == 0
    assert panel.height() >= 540
    assert panel.minimumHeight() == 540
    assert panel.width() <= scroll.viewport().width()

    # À 1280×600, le tableau et toutes les vues disposent de la hauteur du plancher.
    assert panel.view_stack.height() >= 398
    panel._show_table_view()
    qt_app.processEvents()
    assert panel.table.height() == panel.view_stack.height()
    assert panel.table.height() >= 380

    panel._show_timeline_view()
    for _ in range(3):
        qt_app.processEvents()
    timeline = panel.timeline
    assert timeline.minimumSizeHint().height() <= timeline.height()
    canvas_rect = timeline._canvas.geometry()
    footer_rect = timeline._footer_panel.geometry()
    assert canvas_rect.bottom() < footer_rect.top()
    assert footer_rect.bottom() <= timeline.height() - 1
    assert canvas_rect.height() >= 250

    panel._show_gps_view()
    for _ in range(3):
        qt_app.processEvents()
    gps = panel.gps_map
    assert gps.minimumSizeHint().height() <= gps.height()
    assert gps.canvas.geometry().bottom() < gps.footer.geometry().top()
    assert gps.footer.geometry().bottom() <= gps.height() - 1
    assert gps.canvas.height() >= 300

    # La rangée d'actions basse reste atteignable par défilement.
    bar.setValue(bar.maximum())
    for _ in range(3):
        qt_app.processEvents()
    for button in (
        panel.reject_all_button,
        panel.prepare_dataset_button,
    ):
        bottom = button.mapTo(scroll.viewport(), button.rect().bottomLeft()).y()
        assert 0 <= bottom <= scroll.viewport().height()

    # La position de défilement est conservée lors des changements d'espace.
    bar.setValue(min(60, bar.maximum()))
    qt_app.processEvents()
    position = bar.value()
    win.go_to_space(0)
    qt_app.processEvents()
    win.go_to_space(1)
    qt_app.processEvents()
    assert bar.value() == position

    # Un nouveau rapport et un reset ramènent le défilement en haut.
    bar.setValue(bar.maximum())
    qt_app.processEvents()
    assert bar.value() > 0
    _install_report(win, dataset_dir)
    qt_app.processEvents()
    assert bar.value() == 0
    bar.setValue(bar.maximum())
    qt_app.processEvents()
    win._reset_analysis_state()
    qt_app.processEvents()
    assert bar.value() == 0
    assert panel.isHidden() is True
    win.close()


def test_explorer_scroll_absent_1600x900_1280x720_et_actif_1280x700(
    make_main_window, dataset_dir: Path, qt_app
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_report(win, dataset_dir)
    win.resize(1600, 900)
    win.show()
    win.go_to_space(1)
    for _ in range(5):
        qt_app.processEvents()
    scroll = win.explorer_scroll
    panel = win.results_panel
    bar = scroll.verticalScrollBar()

    # Grand écran : pas de défilement, le panneau remplit le viewport comme avant.
    assert bar.maximum() == 0
    assert scroll.horizontalScrollBar().maximum() == 0
    assert panel.height() == scroll.viewport().height()
    assert win.explorer_content.height() == scroll.viewport().height()
    assert panel.view_stack.height() >= 500

    # À 1280×720 (viewport 553 px >= plancher 540 px), aucun défilement.
    win.resize(1280, 720)
    for _ in range(5):
        qt_app.processEvents()
    assert bar.maximum() == 0
    assert panel.minimumHeight() == 540
    assert panel.timeline.minimumSizeHint().height() <= panel.view_stack.height()
    assert panel.gps_map.minimumSizeHint().height() <= panel.view_stack.height()

    # Le défilement n'apparaît qu'en dessous du plancher (1280×700 : 7 px).
    win.resize(1280, 700)
    for _ in range(5):
        qt_app.processEvents()
    assert bar.maximum() > 0
    assert panel.height() == 540
    assert panel.timeline.minimumSizeHint().height() <= panel.view_stack.height()
    assert panel.gps_map.minimumSizeHint().height() <= panel.view_stack.height()
    win.close()


def test_explorer_sans_scroll_pour_ecran_768(
    make_main_window, dataset_dir: Path, qt_app
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_report(win, dataset_dir)
    win.show()
    win.go_to_space(1)
    scroll = win.explorer_scroll
    panel = win.results_panel
    bar = scroll.verticalScrollBar()

    # 768 px écran avec barre de titre Windows : hauteur client ~729–737 px.
    for height in (768, 737, 729):
        win.resize(1280, height)
        for _ in range(5):
            qt_app.processEvents()
        assert bar.maximum() == 0
        assert panel.minimumHeight() == 540
        assert panel.view_stack.height() >= panel.timeline.minimumSizeHint().height()
        assert panel.view_stack.height() >= panel.gps_map.minimumSizeHint().height()
        assert panel.table.height() == panel.view_stack.height()
    win.close()


def test_metashape_panel_under_preparation_space_sans_troncature(
    make_main_window, dataset_dir: Path, qt_app
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_report(win, dataset_dir)
    ops = tuple(
        make_operation(
            f"img_{i:02}.jpg",
            "Accepted",
            "failed_io",
            operation_error="disque plein",
        )
        for i in range(25)
    )
    summary = make_preparation_summary(
        source_path=dataset_dir,
        prep_dir=dataset_dir / "_prep",
        operations=ops,
        is_cancelled=False,
    )
    win.preparation_panel._preparation_finished(summary)
    win.resize(1280, 768)
    win.show()
    win.go_to_space(2)
    for _ in range(5):
        qt_app.processEvents()

    prep_layout = win.preparation_content.layout()
    assert prep_layout.spacing() == 13
    assert prep_layout.itemAt(0).widget() is win.preparation_panel
    assert prep_layout.itemAt(1).widget() is win.metashape_panel

    for height in (768, 737, 720, 600):
        win.resize(1280, height)
        for _ in range(5):
            qt_app.processEvents()
        assert win.space_stack.currentWidget() is win.preparation_space
        assert win.preparation_panel.isVisible()
        assert win.metashape_panel.isVisible()
        prep_geom = win.preparation_panel.geometry()
        ms_geom = win.metashape_panel.geometry()
        assert prep_geom.height() >= win.preparation_panel.minimumSizeHint().height()
        assert ms_geom.top() >= prep_geom.bottom() + 1
        assert ms_geom.height() >= win.metashape_panel.minimumSizeHint().height()
        assert ms_geom.bottom() <= win.preparation_content.rect().bottom()
        scroll = win.preparation_scroll.verticalScrollBar()
        if win.preparation_content.height() > win.preparation_scroll.viewport().height():
            assert scroll.maximum() > 0
            scroll.setValue(scroll.maximum())
            qt_app.processEvents()
            bottom = win.metashape_panel.mapTo(
                win.preparation_scroll.viewport(),
                win.metashape_panel.rect().bottomLeft(),
            ).y()
            assert bottom <= win.preparation_scroll.viewport().height()
            scroll.setValue(0)
    win.close()


def test_metashape_labels_wrap_without_horizontal_overflow(
    make_main_window, dataset_dir: Path, qt_app
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_report(win, dataset_dir)
    panel = win.metashape_panel
    assert "Projet : absent. Déplacez d'abord les rejets" in (
        panel.metashape_project_label.text()
    )
    for label in (
        panel.metashape_status_label,
        panel.machine_info_label,
        panel.metashape_project_label,
    ):
        assert label.wordWrap() is True

    win.resize(1280, 768)
    win.show()
    win.go_to_space(2)
    for _ in range(8):
        qt_app.processEvents()

    scroll = win.preparation_scroll
    viewport = scroll.viewport()
    assert scroll.horizontalScrollBar().maximum() == 0
    assert win.preparation_content.width() <= viewport.width()
    assert win.preparation_panel.width() <= viewport.width()
    assert panel.width() <= viewport.width()
    # Le panneau Metashape ne doit plus imposer sa largeur au contenu de l'espace.
    assert panel.minimumSizeHint().width() <= win.preparation_panel.minimumSizeHint().width()
    for widget in (
        win.preparation_panel.prepare_button,
        win.preparation_panel.keep_names_checkbox,
        panel.create_psx_button,
        panel.open_psx_button,
    ):
        right_x = widget.mapTo(viewport, widget.rect().topRight()).x()
        assert right_x < viewport.width()
    project_label = panel.metashape_project_label
    assert project_label.height() >= project_label.heightForWidth(project_label.width())
    win.close()


def test_preparation_help_label_spans_full_panel_width_at_800x600(
    make_main_window, dataset_dir: Path, qt_app
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_report(win, dataset_dir)
    win.resize(800, 600)
    win.show()
    win.go_to_space(2)
    for _ in range(8):
        qt_app.processEvents()

    panel = win.preparation_panel
    label = panel.prep_help_label
    assert panel.isVisible()
    # Le texte d'aide occupe toute la largeur du panneau (colonnes 0 à 2),
    # y compris sous la colonne du bouton et de la case à cocher.
    checkbox = panel.keep_names_checkbox
    assert label.geometry().right() >= checkbox.geometry().right()
    assert label.width() > checkbox.x() - label.x()
    assert label.height() >= label.heightForWidth(label.width())
    win.close()


def test_preparation_help_label_wrapped_height_and_progress_row(
    make_main_window, dataset_dir: Path, qt_app
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    photos = tuple(
        make_photo(f"teste_Origine - Copy_{i:03d}.JPG") for i in range(1, 151)
    )
    report = make_report(
        source_path=dataset_dir,
        photos=photos,
        default_dataset_name="teste_Origine - Copy",
    )
    win._analysis_finished(report)
    win.resize(1280, 600)
    win.show()
    win.go_to_space(2)
    for _ in range(10):
        qt_app.processEvents()

    panel = win.preparation_panel
    label = panel.prep_help_label
    assert panel.prep_progress_row.isHidden() is True

    def _assert_help_not_clipped() -> None:
        assert label.width() > 0
        needed = label.heightForWidth(label.width())
        assert needed > 0
        assert label.minimumHeight() >= needed
        assert label.height() >= needed

    _assert_help_not_clipped()
    assert "Aperçu" in label.text()

    # Contrainte verticale proche d'un écran 1280x600 (barres de titre/tâche).
    win.resize(1280, 520)
    for _ in range(5):
        qt_app.processEvents()
    _assert_help_not_clipped()

    panel.set_dataset_name("teste_Origine - Copy avec un nom plus long que deux lignes")
    for _ in range(5):
        qt_app.processEvents()
    _assert_help_not_clipped()

    panel.keep_names_checkbox.setChecked(True)
    for _ in range(5):
        qt_app.processEvents()
    _assert_help_not_clipped()

    # La rangée de progression n'occupe de place que pendant une opération.
    panel.progress_started.emit("Préparation en cours…")
    assert panel.prep_progress_row.isHidden() is False
    panel.progress_finished.emit()
    assert panel.prep_progress_row.isHidden() is True
    win.close()


def test_dashboard_values_not_clipped_in_analyse_et_vue_globale(
    make_main_window, dataset_dir: Path, qt_app
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_report(win, dataset_dir)
    win.show()
    for width, height in ((1920, 600), (1366, 600), (1240, 860)):
        win.resize(width, height)
        win.go_to_space(0)
        for _ in range(10):
            qt_app.processEvents()
        dashboard = win.dashboard
        assert dashboard.isVisible()
        bottom = dashboard.mapTo(
            win.source_space, dashboard.rect().bottomLeft()
        ).y()
        assert bottom <= win.source_space.height()
        for label in dashboard.labels.values():
            assert label.height() >= label.heightForWidth(label.width())

    # À 1240×860, tout tient sans défilement local.
    dashboard = win.dashboard
    assert dashboard.scroll_area.verticalScrollBar().maximum() == 0
    win.close()


def test_preparation_finished_scrollable_without_overlap_1280x600(
    make_main_window, dataset_dir: Path, qt_app
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    photos = tuple(
        make_photo(f"teste_Origine - Copy_{i:03d}.JPG") for i in range(1, 151)
    )
    report = make_report(
        source_path=dataset_dir,
        photos=photos,
        default_dataset_name="teste_Origine - Copy",
    )
    win._analysis_finished(report)
    win.resize(1280, 600)
    win.show()
    win.go_to_space(2)
    for _ in range(10):
        qt_app.processEvents()

    panel = win.preparation_panel
    panel.keep_names_checkbox.setChecked(True)
    ops = tuple(
        make_operation(f"img_{i:02d}.jpg", "Accepted", "skipped_already_done")
        for i in range(150)
    ) + tuple(
        make_operation(f"rej_{i}.jpg", "Rejected", "moved") for i in range(5)
    )
    summary = make_preparation_summary(
        source_path=dataset_dir,
        prep_dir=dataset_dir / "_prep",
        operations=ops,
        is_cancelled=False,
    )
    panel._preparation_finished(summary)
    for _ in range(10):
        qt_app.processEvents()

    help_geom = panel.prep_help_label.geometry()
    summary_geom = panel.prep_summary_scroll.geometry()
    after_geom = panel.after_prep_row.geometry()
    assert help_geom.bottom() < summary_geom.top()
    assert summary_geom.bottom() < after_geom.top()
    assert after_geom.bottom() <= panel.rect().bottom()
    assert panel.height() >= panel.minimumSizeHint().height()
    assert panel.prep_summary_label.height() == panel.prep_summary_label.heightForWidth(
        panel.prep_summary_label.width()
    )
    assert panel.prep_summary_scroll.verticalScrollBar().maximum() == 0
    assert panel.prep_mapping_label.isHidden() is False
    assert not hasattr(panel, "outputs_button")

    scroll = win.preparation_scroll.verticalScrollBar()
    if win.preparation_content.height() > win.preparation_scroll.viewport().height():
        assert scroll.maximum() > 0
        scroll.setValue(scroll.maximum())
        qt_app.processEvents()
        bottom = win.metashape_panel.mapTo(
            win.preparation_scroll.viewport(),
            win.metashape_panel.rect().bottomLeft(),
        ).y()
        assert bottom <= win.preparation_scroll.viewport().height()

    win._reset_analysis_state()
    assert win.preparation_scroll.verticalScrollBar().value() == 0
    win.close()


def test_preparation_bilan_scroll_and_mapping_reset(
    make_main_window, dataset_dir: Path, qt_app
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_report(win, dataset_dir)
    panel = win.preparation_panel
    assert panel.prep_summary_scroll.isHidden() is True
    assert panel.after_prep_row.isHidden() is True

    ops = tuple(
        make_operation(
            f"img_{i:02}.jpg",
            "Accepted",
            "failed_io",
            operation_error="disque plein",
        )
        for i in range(25)
    )
    summary = make_preparation_summary(
        source_path=dataset_dir,
        prep_dir=dataset_dir / "_prep",
        operations=ops,
        is_cancelled=False,
    )
    win.show()
    win.resize(1280, 720)
    panel._preparation_finished(summary)
    win.go_to_space(2)
    qt_app.processEvents()

    assert panel.prep_summary_scroll.isHidden() is False
    assert panel.prep_summary_scroll.maximumHeight() == 220
    assert panel.prep_summary_scroll.widgetResizable() is True
    # 20 lignes d'anomalies + en-tête dépassent la hauteur plafonnée : la liste
    # reste consultable par défilement local au lieu d'être tronquée par la page.
    assert panel.prep_summary_scroll.verticalScrollBar().maximum() > 0
    assert panel.after_prep_row.isHidden() is False
    assert panel.prep_mapping_label.isHidden() is False
    assert not hasattr(panel, "outputs_button")

    win._reset_analysis_state()
    assert panel.prep_summary_scroll.isHidden() is True
    assert panel.after_prep_row.isHidden() is True
    win.close()
