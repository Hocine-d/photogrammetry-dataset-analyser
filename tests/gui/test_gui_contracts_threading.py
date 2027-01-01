"""Contrats de threading et de cycle de vie de ``MainWindow``.

Invariants protégés :
- état initial des panneaux et bannière ExifTool ;
- garde du worker unique (``is_thread_running``) et rollbacks de démarrage
  des panneaux Préparation, Metashape et EXIF ;
- verrouillage des contrôles pendant une tâche et verrou d'entrée EXIF global
  (filtre d'événements, clic Annuler atteignant le worker) ;
- persistance des paramètres isolés et ``closeEvent`` (refus si worker actif,
  arrêt des timers à la fermeture).
"""

from __future__ import annotations

import copy
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QCloseEvent, QMouseEvent
from PySide6.QtWidgets import QDialog, QMessageBox

import gui.main_window as main_window_mod
from config.loader import load_config
from core import dataset_scanner
from core.exceptions import ConfigError
from gui.preparation_panel import PreparationPanel
from gui.worker_runner import WorkerTask
from gui.workers import PreparationPrecheckWorker
from readers.exiftool_client import ExifToolClient
from services import dataset_preparer, exif_editor, metashape_launcher
from tests.conftest import FakeExifToolClient, ModalDialogController
from tests.factories import (
    make_exif_edit_summary,
    make_photo,
    make_precheck,
    make_preparation_plan,
    make_report,
)
from tests.gui.main_window_helpers import (
    _click_widget_via_window,
    _install_complete_report,
)


def test_initial_visibility_and_exiftool_banner(make_main_window) -> None:
    unavailable = FakeExifToolClient(available=False)
    win_limited = make_main_window(exiftool_client=unavailable)
    win_limited.show()

    assert win_limited.source_panel.isVisible()
    for panel in (
        win_limited.progress_panel,
        win_limited.results_panel,
        win_limited.preparation_panel,
        win_limited.report_panel,
        win_limited.metashape_panel,
        win_limited.exif_panel,
        win_limited.header_dataset_label,
    ):
        assert not panel.isVisible()

    assert win_limited._banner_label.isVisible()
    assert "exif_analysis_incomplete" in win_limited._banner_label.text()

    available = FakeExifToolClient(available=True)
    win_ok = make_main_window(exiftool_client=available)
    win_ok.show()
    assert not win_ok._banner_label.isVisible()


def test_start_analysis_ignored_when_thread_running(
    make_main_window, dataset_dir: Path, make_jpeg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contrat : garde du worker unique — une analyse est ignorée tant que le thread tourne."""
    make_jpeg("img_01.jpg")
    win = make_main_window(exiftool_client=FakeExifToolClient())
    win.source_panel.folder_edit.setText(str(dataset_dir))
    win.source_panel.stop_scan_timer()

    monkeypatch.setattr(win.coordinator, "is_thread_running", lambda: True)
    started_calls: list[Any] = []

    def fake_start(*args, **_kwargs) -> bool:
        started_calls.append(args)
        return True

    monkeypatch.setattr(win.coordinator, "start", fake_start)

    win._start_analysis()
    assert started_calls == []


def test_start_analysis_rollback_when_coordinator_refuses(
    make_main_window, dataset_dir: Path, make_jpeg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contrat : refus de démarrage de l'analyse = rollback UI sans progression résiduelle."""
    make_jpeg("img_01.jpg")
    win = make_main_window(exiftool_client=FakeExifToolClient())
    win.show()
    win.source_panel.folder_edit.setText(str(dataset_dir))
    win.source_panel.stop_scan_timer()

    monkeypatch.setattr(win.coordinator, "start", lambda *a, **kw: False)
    win._start_analysis()

    assert not win.progress_panel.isVisible()
    assert win.source_panel.analyze_button.isEnabled()
    assert win.source_panel.folder_edit.isEnabled()
    assert win.source_panel.browse_button.isEnabled()
    assert win.source_panel.settings_button.isEnabled()
    assert "une opération est encore active" in win.status_message_label.text()


def test_preparation_panel_rollback_when_start_returns_false(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contrat : rollback du panneau Préparation quand le coordinateur refuse le worker."""
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    win.show()
    _install_complete_report(win, report)

    modal_dialogs.question_result = QMessageBox.Yes
    monkeypatch.setattr(
        dataset_preparer.DatasetPreparer,
        "precheck",
        lambda self: make_precheck(can_proceed=True),
    )
    monkeypatch.setattr(
        dataset_preparer.DatasetPreparer,
        "build_plan",
        lambda self, name, decisions, keep_names=False, start_index=1: (
            make_preparation_plan(source_path=dataset_dir)
        ),
    )
    monkeypatch.setattr(win.coordinator, "start", lambda *a, **kw: False)

    win.preparation_panel.prepare_button.click()

    assert not win.progress_panel.isVisible()
    assert win.results_panel.reject_all_button.isEnabled()
    assert win.preparation_panel.prepare_button.isEnabled()
    assert "une opération est encore active" in win.status_message_label.text()


def test_metashape_panel_rollback_when_start_returns_false(
    make_main_window, dataset_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contrat : rollback du panneau Metashape quand le coordinateur refuse le worker."""
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    win.metashape_panel._executable = Path("metashape.exe")

    monkeypatch.setattr(
        metashape_launcher, "has_exploitable_preparation", lambda *_a, **_kw: True
    )
    monkeypatch.setattr(metashape_launcher, "is_project_open", lambda *_a, **_kw: False)
    win.metashape_panel.refresh_buttons()
    assert win.metashape_panel.create_psx_button.isEnabled()
    monkeypatch.setattr(win.coordinator, "start", lambda *a, **kw: False)

    win.metashape_panel.create_psx_button.click()

    assert win.metashape_panel.create_psx_button.isEnabled()
    assert "Impossible de démarrer Metashape" in win.status_message_label.text()


def test_exif_panel_rollback_when_start_returns_false(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contrat : rollback du panneau EXIF quand le coordinateur refuse le worker, sans écriture."""
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    win.show()
    _install_complete_report(win, report)
    win.go_to_space(3)
    win.exif_panel.show()

    monkeypatch.setattr(win.coordinator, "start", lambda *a, **kw: False)
    modal_dialogs.question_result = QMessageBox.Yes
    win.exif_panel.exif_export_button.click()

    assert modal_dialogs.recorded[-1][:2] == (
        "QMessageBox.question",
        "Exporter les GPS",
    )
    assert not win.exif_panel.exif_progress_bar.isVisible()
    assert win.exif_panel.exif_info_label.isVisible()
    assert win.exif_panel.exif_export_button.isEnabled()
    assert "une opération est encore active" in win.status_message_label.text()


def test_coordinator_error_and_cancel_routing(
    make_main_window, monkeypatch: pytest.MonkeyPatch
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    cancel_flags = {"value": True}
    monkeypatch.setattr(
        type(win.coordinator),
        "can_cancel",
        property(lambda _self: cancel_flags["value"]),
    )
    win.progress_panel.cancel_button.setEnabled(False)

    win.coordinator.busy_changed.emit(WorkerTask.ANALYSIS)
    assert win.progress_panel.cancel_button.isEnabled()

    # Le bouton Annuler suit can_cancel (tâche non annulable → désactivé).
    cancel_flags["value"] = False
    win.coordinator.busy_changed.emit(WorkerTask.METASHAPE)
    assert not win.progress_panel.cancel_button.isEnabled()
    win.coordinator.busy_changed.emit(WorkerTask.IDLE)
    assert not win.progress_panel.cancel_button.isEnabled()

    win.coordinator.cancel_announced.emit()
    assert win.status_message_label.text() == "Annulation demandée…"

    long_err = (
        "Archivage annulé : accès refusé lors de l'archivage de « _prep » "
        "(C:\\data\\_prep).\nDétails techniques."
    )
    win.coordinator._on_worker_error(long_err)
    assert win.coordinator.fatal_error is None
    assert "accès refusé sur « _prep »" in win.status_message_label.text()
    assert win.status_message_label.toolTip() == long_err


def test_analysis_busy_locks_folder_selection_until_idle(
    make_main_window, dataset_dir: Path
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    win.source_panel.folder_edit.setText(str(dataset_dir))
    win.source_panel.stop_scan_timer()
    assert win.source_panel.folder_edit.isEnabled()
    assert win.source_panel.browse_button.isEnabled()
    assert win.source_panel.settings_button.isEnabled()

    # Toute tâche active verrouille les contrôles source, avec la raison affichée.
    win.coordinator.busy_changed.emit(WorkerTask.PREPARATION)
    for widget in (
        win.source_panel.folder_edit,
        win.source_panel.browse_button,
        win.source_panel.settings_button,
    ):
        assert not widget.isEnabled()
        assert "Préparation en cours" in widget.toolTip()
    assert not win.source_panel.analyze_button.isEnabled()
    assert "cours" in win.source_panel.analyze_button.toolTip()

    win.coordinator.busy_changed.emit(WorkerTask.ANALYSIS)
    for widget in (
        win.source_panel.folder_edit,
        win.source_panel.browse_button,
        win.source_panel.settings_button,
    ):
        assert not widget.isEnabled()
        assert "Analyse en cours" in widget.toolTip()

    win.coordinator.busy_changed.emit(WorkerTask.IDLE)
    for widget in (
        win.source_panel.folder_edit,
        win.source_panel.browse_button,
        win.source_panel.settings_button,
    ):
        assert widget.isEnabled()
        assert widget.toolTip() == ""
    assert "cours" not in win.source_panel.analyze_button.toolTip()


def test_worker_idle_re_enables_analyze_button_after_scan_during_other_worker(
    make_main_window,
    dataset_dir: Path,
    make_jpeg,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("img_01.jpg")
    win = make_main_window(exiftool_client=FakeExifToolClient())
    win.source_panel.folder_edit.setText(str(dataset_dir))
    win.source_panel.stop_scan_timer()

    running = {"value": True}
    monkeypatch.setattr(
        win.coordinator, "is_thread_running", lambda: running["value"]
    )
    win.coordinator._active_task = WorkerTask.PREPARATION
    win.source_panel.update_candidate_count()
    assert not win.source_panel.analyze_button.isEnabled()
    assert "cours" in win.source_panel.analyze_button.toolTip()

    scans: list[Path] = []
    monkeypatch.setattr(
        dataset_scanner,
        "scan_dataset",
        lambda folder, _cfg: scans.append(Path(folder)),
    )
    win.coordinator.finish(WorkerTask.PREPARATION)
    assert win.coordinator.active_task is WorkerTask.IDLE
    # Le thread précédent tourne encore : les gardes is_busy maintiennent le
    # verrouillage jusqu'à l'arrêt réel (signal thread_finished), sans rescan.
    assert win.coordinator.is_busy is True
    assert not win.source_panel.analyze_button.isEnabled()
    assert scans == []
    running["value"] = False
    win.coordinator.thread_finished.emit()
    assert win.coordinator.is_busy is False
    assert win.source_panel.analyze_button.isEnabled()
    # Retour à IDLE sans changement disque : réévaluation sans rescan.
    assert scans == []

    # Un scan explicite (changement de dossier) réévalue l'état courant : un
    # dossier devenu introuvable laisse le bouton désactivé.
    win.source_panel.folder_edit.setText(str(dataset_dir / "absent"))
    win.source_panel.stop_scan_timer()
    win.source_panel.update_candidate_count()
    assert not win.source_panel.analyze_button.isEnabled()
    assert win.source_panel.candidate_label.text() == "Dossier introuvable."
    assert win.source_panel.analyze_button.toolTip() == "Dossier introuvable."
    # Une simple émission IDLE ne relance pas de scan ni ne change le libellé.
    win.coordinator.busy_changed.emit(WorkerTask.IDLE)
    assert scans == []
    assert win.source_panel.candidate_label.text() == "Dossier introuvable."


def test_busy_worker_locks_exif_preparation_and_metashape_buttons(
    make_main_window, dataset_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    win.metashape_panel._executable = Path("metashape.exe")
    monkeypatch.setattr(
        metashape_launcher, "has_exploitable_preparation", lambda *_a, **_kw: True
    )
    monkeypatch.setattr(metashape_launcher, "is_project_open", lambda *_a, **_kw: False)
    win.exif_panel.show()

    win.coordinator.busy_changed.emit(WorkerTask.EXIF)

    exif_buttons = (
        win.exif_panel.exif_export_button,
        win.exif_panel.exif_strip_gps_button,
        win.exif_panel.exif_strip_all_button,
    )
    for button in exif_buttons:
        assert not button.isEnabled()
        assert "cours" in button.toolTip()
    assert not win.preparation_panel.prepare_button.isEnabled()
    assert "cours" in win.preparation_panel.prepare_button.toolTip()
    assert not win.metashape_panel.create_psx_button.isEnabled()
    assert "cours" in win.metashape_panel.create_psx_button.toolTip()
    assert not win.metashape_panel.open_psx_button.isEnabled()
    assert "cours" in win.metashape_panel.open_psx_button.toolTip()
    assert not win.source_panel.settings_button.isEnabled()
    assert "EXIF" in win.source_panel.settings_button.toolTip()

    win.coordinator.busy_changed.emit(WorkerTask.IDLE)

    for button in exif_buttons:
        assert button.isEnabled()
        assert button.toolTip() == ""
    assert win.preparation_panel.prepare_button.isEnabled()
    assert win.preparation_panel.prepare_button.toolTip() == ""
    assert win.metashape_panel.create_psx_button.isEnabled()
    assert win.metashape_panel.create_psx_button.toolTip() == ""
    # Aucun .psx existant : le bouton Ouvrir reste désactivé avec sa raison.
    assert not win.metashape_panel.open_psx_button.isEnabled()
    assert "Aucun projet Metashape" in win.metashape_panel.open_psx_button.toolTip()
    assert win.source_panel.settings_button.isEnabled()
    assert win.source_panel.settings_button.toolTip() == ""


@pytest.mark.parametrize("operation", ["export_gps", "strip_gps", "strip_all"])
def test_exif_worker_locks_whole_window_except_cancel(
    make_main_window, qtbot, dataset_dir: Path, operation: str
) -> None:
    """Contrat : pendant une opération EXIF, toute l'interface est verrouillée sauf Annuler."""
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    win.show()
    win.go_to_space(3)
    assert win.current_space == 3
    win.exif_panel._exif_ui_busy()
    clicks: list[bool] = []
    win.exif_panel.exif_cancel_button.clicked.connect(lambda: clicks.append(True))

    win.coordinator._active_task = WorkerTask.EXIF
    win.coordinator._exif_operation = operation
    win.coordinator.busy_changed.emit(WorkerTask.EXIF)

    assert win._exif_input_locked
    locked_widgets = (
        win.workflow_nav,
        win.source_panel,
        win.progress_panel,
        win.dashboard,
        win.results_panel,
        win.preparation_panel,
        win.metashape_panel,
        win.report_panel,
        win.exif_panel.exif_safe_section,
        win.exif_panel.exif_danger_section,
    )
    for widget in locked_widgets:
        assert not widget.isEnabled()
    assert win.exif_panel.exif_cancel_button.isEnabled()
    assert win.exif_panel.exif_progress_row.isEnabled()

    press = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        QPointF(2.0, 2.0),
        QPointF(2.0, 2.0),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    assert win.eventFilter(win.results_panel.view_stack, press) is True
    assert win.eventFilter(win.exif_panel.exif_progress_bar, press) is True
    assert win.eventFilter(win.exif_panel.exif_cancel_button, press) is False
    # Les événements natifs ciblant la fenêtre sont laissés passer pour que Qt
    # les traduise vers le widget réel où le filtre décide.
    assert win.windowHandle() is not None
    assert win.eventFilter(win.windowHandle(), press) is False

    win.go_to_space(0)
    win.workflow_nav.space_requested.emit(0)
    assert win.current_space == 3
    qtbot.wait(0)
    _click_widget_via_window(win, win.workflow_nav.step_buttons[0])
    assert win.current_space == 3
    _click_widget_via_window(win, win.exif_panel.exif_cancel_button)
    assert clicks == [True]

    win.coordinator.finish(WorkerTask.EXIF)
    assert not win._exif_input_locked
    for widget in locked_widgets:
        assert widget.isEnabled()
    assert win.exif_panel.exif_export_button.isEnabled()
    win.go_to_space(0)
    assert win.current_space == 0


def test_exif_busy_without_operation_keeps_selective_lock_only(
    make_main_window, dataset_dir: Path
) -> None:
    """Contrat : sans opération EXIF connue, seul le verrou sélectif des actions s'applique."""
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)

    # Sans exif_operation renseignée (émission synthétique), pas de verrou global.
    win.coordinator._active_task = WorkerTask.EXIF
    win.coordinator.busy_changed.emit(WorkerTask.EXIF)

    assert not win._exif_input_locked
    assert win.workflow_nav.isEnabled()
    assert win.results_panel.isEnabled()
    assert win.report_panel.isEnabled()
    assert win.exif_panel.exif_safe_section.isEnabled()
    assert not win.report_panel.export_button.isEnabled()
    assert not win.exif_panel.exif_export_button.isEnabled()

    win.coordinator.finish(WorkerTask.EXIF)
    assert not win._exif_input_locked


@pytest.mark.parametrize("operation", ["export_gps", "strip_gps", "strip_all"])
def test_exif_cancel_click_reaches_running_worker(
    make_main_window,
    qtbot,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    """Contrat : le clic Annuler traverse le filtre d'événements et atteint le worker EXIF."""
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    win.show()
    win.go_to_space(3)
    seen_cancel = threading.Event()

    def fake_operation(source, config, client, cancel_check=None, callbacks=None):
        cancel = cancel_check or (lambda: False)
        for index in range(250):
            if cancel():
                seen_cancel.set()
                break
            if callbacks is not None and callbacks.on_progress is not None:
                callbacks.on_progress(index + 1, 250, f"file_{index}.jpg")
            time.sleep(0.02)
        return make_exif_edit_summary(operation=operation, processed_count=0)

    monkeypatch.setattr(exif_editor, operation, fake_operation)
    win.exif_panel._run_exif_worker(operation)
    qtbot.waitUntil(lambda: win._exif_input_locked, timeout=2000)
    qtbot.waitUntil(win.exif_panel.exif_cancel_button.isVisible, timeout=2000)
    assert win.exif_panel.exif_cancel_button.isEnabled()
    cancel = win.exif_panel.exif_cancel_button
    _click_widget_via_window(win, cancel)
    assert win.coordinator.cancel_requested
    qtbot.waitUntil(seen_cancel.is_set, timeout=3000)
    qtbot.waitUntil(lambda: not win._exif_input_locked, timeout=3000)
    qtbot.waitUntil(lambda: not win.coordinator.is_busy, timeout=3000)
    assert win.workflow_nav.isEnabled()


def test_panels_refresh_enabled_without_report_and_without_metashape(
    make_main_window, dataset_dir: Path
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())

    win.exif_panel.refresh_enabled()
    for button in (
        win.exif_panel.exif_export_button,
        win.exif_panel.exif_strip_gps_button,
        win.exif_panel.exif_strip_all_button,
    ):
        assert not button.isEnabled()
        assert "Aucune analyse" in button.toolTip()
    win.preparation_panel.refresh_enabled()
    assert not win.preparation_panel.prepare_button.isEnabled()
    assert "Aucune analyse" in win.preparation_panel.prepare_button.toolTip()
    win.metashape_panel.refresh_buttons()
    assert not win.metashape_panel.create_psx_button.isEnabled()
    assert not win.metashape_panel.open_psx_button.isEnabled()
    assert "Aucune analyse" in win.metashape_panel.create_psx_button.toolTip()

    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    _install_complete_report(win, report)

    # Rapport présent mais exécutable Metashape absent : raison explicite.
    assert not win.metashape_panel.create_psx_button.isEnabled()
    assert "n'est pas détecté" in win.metashape_panel.create_psx_button.toolTip()
    assert "n'est pas détecté" in win.metashape_panel.open_psx_button.toolTip()
    win.exif_panel.refresh_enabled()
    assert win.exif_panel.exif_export_button.isEnabled()
    assert win.exif_panel.exif_export_button.toolTip() == ""
    assert win.preparation_panel.prepare_button.isEnabled()
    assert win.preparation_panel.prepare_button.toolTip() == ""


def test_source_scan_runs_only_when_disk_may_change(
    make_main_window,
    dataset_dir: Path,
    make_jpeg,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("img_01.jpg")
    win = make_main_window(exiftool_client=FakeExifToolClient())
    win.source_panel.folder_edit.setText(str(dataset_dir))
    win.source_panel.stop_scan_timer()
    win.source_panel.update_candidate_count()
    assert win.source_panel.analyze_button.isEnabled()

    scans: list[Path] = []
    original_scan = dataset_scanner.scan_dataset

    def counting_scan(folder: Path, config):
        scans.append(Path(folder))
        return original_scan(folder, config)

    monkeypatch.setattr(dataset_scanner, "scan_dataset", counting_scan)

    for task in (
        WorkerTask.ANALYSIS,
        WorkerTask.PREPARATION,
        WorkerTask.METASHAPE,
        WorkerTask.EXIF,
        WorkerTask.IDLE,
    ):
        win.coordinator.busy_changed.emit(task)
    assert scans == []

    # Micro-cycle précontrôle → exécution (IDLE intermédiaire) : pas de scan.
    win.coordinator.busy_changed.emit(WorkerTask.PREPARATION)
    win.coordinator.busy_changed.emit(WorkerTask.IDLE)
    assert scans == []

    # Fin de préparation (même annulée) : le disque a pu changer, un seul scan.
    win._on_preparation_completed(None, True)
    assert scans == [dataset_dir]


def test_preparation_execution_start_failure_refreshes_enabled(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    modal_dialogs.question_result = QMessageBox.Yes
    monkeypatch.setattr(
        dataset_preparer.DatasetPreparer,
        "precheck",
        lambda self: make_precheck(can_proceed=True),
    )
    monkeypatch.setattr(
        dataset_preparer.DatasetPreparer,
        "build_plan",
        lambda self, name, decisions, keep_names=False, start_index=1: (
            make_preparation_plan(source_path=dataset_dir)
        ),
    )
    launched: list[str] = []

    def start_worker(worker, *, finished_slot=None, extra_slots=None) -> bool:
        if isinstance(worker, PreparationPrecheckWorker):
            worker.finished.connect(finished_slot)
            worker.run()
            return True
        launched.append(type(worker).__name__)
        return False

    panel = PreparationPanel(
        win.session, win.coordinator, win, start_worker=start_worker
    )
    panel.set_dataset_name("dataset")
    panel.status_message.connect(win._set_status_message)
    panel.prepare_button.click()

    assert launched == ["PreparationWorker"]
    assert panel.prepare_button.isEnabled()
    assert panel.prepare_button.toolTip() == ""
    assert "une opération est encore active" in win.status_message_label.text()


def test_open_settings_saves_isolated_config_and_respects_stale_banner(
    make_main_window,
    isolated_settings_path: Path,
    default_cfg: dict[str, Any],
    modal_dialogs: ModalDialogController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient(available=False))
    win.show()
    win._mark_analysis_stale()
    stale_banner = win._banner_label.text()

    updated = copy.deepcopy(default_cfg)
    updated["exiftool"]["timeout_seconds"] = 45.0

    class _FakeSettingsDialog:
        def __init__(self, _cfg, _parent=None) -> None:
            pass

        def exec(self) -> int:
            return QDialog.Accepted

        def config(self) -> dict[str, Any]:
            return updated

    recreated_clients: list[Any] = []

    def from_config(_cls, cfg):
        recreated_clients.append(cfg)
        return FakeExifToolClient(available=True)

    monkeypatch.setattr(main_window_mod, "SettingsDialog", _FakeSettingsDialog)
    monkeypatch.setattr(ExifToolClient, "from_config", classmethod(from_config))

    win._open_settings()

    assert isolated_settings_path.is_file()
    persisted = load_config(isolated_settings_path)
    assert persisted["exiftool"]["timeout_seconds"] == 45.0
    assert len(recreated_clients) == 1
    # La bannière d'obsolescence est prioritaire sur la bannière ExifTool.
    assert win._banner_label.text() == stale_banner

    # Hors état obsolète, l'apparition d'ExifTool masque la bannière.
    win.session.analysis_stale = False
    win._open_settings()
    assert not win._banner_label.isVisible()

    # Si save_config échoue, une alerte non bloquante est affichée.
    monkeypatch.setattr(
        main_window_mod,
        "save_config",
        lambda *_a, **_kw: (_ for _ in ()).throw(ConfigError("disque lecture seule")),
    )
    win._open_settings()
    assert modal_dialogs.recorded[-1][:2] == ("QMessageBox.warning", "Paramètres")


def test_close_event_refused_while_worker_busy_and_accepted_when_idle(
    make_main_window,
    modal_dialogs: ModalDialogController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())

    monkeypatch.setattr(win.coordinator, "cleanup", lambda: False)
    blocked_event = QCloseEvent()
    win.closeEvent(blocked_event)
    assert not blocked_event.isAccepted()
    assert not win.coordinator.closing
    assert modal_dialogs.recorded[-1][:2] == ("QMessageBox.information", "Opération en cours")

    win.source_panel._scan_timer.start()
    win.metashape_panel._open_timer.start()
    monkeypatch.setattr(win.coordinator, "cleanup", lambda: True)
    ok_event = QCloseEvent()
    win.closeEvent(ok_event)
    assert ok_event.isAccepted()
    assert not win.source_panel._scan_timer.isActive()
    assert not win.metashape_panel._open_timer.isActive()


def test_busy_worker_locks_exports_exif_and_explorer_actions(
    make_main_window, dataset_dir: Path
) -> None:
    """Contrat : un worker actif verrouille exports, actions EXIF et rejets de l'Explorateur."""
    report = make_report(
        source_path=dataset_dir,
        photos=(make_photo("a.jpg"),),
        default_dataset_name="dataset",
    )
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    win.show()

    win.coordinator.busy_changed.emit(WorkerTask.EXIF)
    assert not win.report_panel.export_button.isEnabled()
    assert "cours" in win.report_panel.export_button.toolTip()
    assert not win.exif_panel.exif_export_button.isEnabled()
    assert "cours" in win.exif_panel.exif_export_button.toolTip()
    assert not win.results_panel.reject_all_button.isEnabled()
    assert "cours" in win.results_panel.reject_all_button.toolTip()
    assert not win.results_panel.reject_filtered_button.isEnabled()
    assert "cours" in win.results_panel.reject_filtered_button.toolTip()
    assert not win.results_panel.clear_rejections_button.isEnabled()
    assert "cours" in win.results_panel.clear_rejections_button.toolTip()
    assert win.results_panel.proxy.lock_reason is None

    win.coordinator.busy_changed.emit(WorkerTask.IDLE)
    assert win.report_panel.export_button.isEnabled()
    assert win.exif_panel.exif_export_button.isEnabled()
    assert win.results_panel.reject_all_button.isEnabled()
    assert win.results_panel.reject_all_button.toolTip() == ""
    assert win.results_panel.reject_filtered_button.toolTip() == ""
    assert win.results_panel.clear_rejections_button.toolTip() == ""
