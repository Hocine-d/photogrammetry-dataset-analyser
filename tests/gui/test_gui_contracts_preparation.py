"""Contrats de préparation du dataset (``PreparationPanel``).

Invariants protégés :
- précontrôle lourd hors thread UI et hook ``start_worker`` ;
- aperçu, reprise, ``keep_names`` et validation temps réel du nom ;
- verrouillage continu des panneaux pendant le flux de précontrôle ;
- erreurs d'archivage partiel (détails de récupération transmis au dialogue) ;
- bilan, compteur d'anomalies, traçabilité ``rename_mapping.csv`` et reprise.
"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QDialog, QGridLayout, QLabel, QMessageBox, QPushButton

from core.models import PhotoStatus
from gui.preparation_panel import PreparationPanel
from gui.worker_runner import WorkerTask
from gui.workers import PreparationPrecheckWorker
from services import dataset_preparer, metashape_launcher
from tests.conftest import FakeExifToolClient, ModalDialogController
from tests.factories import (
    make_operation,
    make_photo,
    make_precheck,
    make_preparation_plan,
    make_preparation_summary,
    make_report,
)
from tests.gui.main_window_helpers import _install_complete_report


def test_start_preparation_handles_preparer_construction_error(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)

    def failing_preparer(*_args, **_kwargs):
        raise OSError("config préparation inaccessible")

    monkeypatch.setattr(dataset_preparer, "DatasetPreparer", failing_preparer)
    with caplog.at_level("WARNING", logger="gui.preparation_panel"):
        win.preparation_panel.prepare_button.click()

    kind, title, message = modal_dialogs.recorded[-1]
    assert (kind, title) == ("QMessageBox.warning", "Préparation refusée")
    assert "config préparation inaccessible" in message
    assert "config préparation inaccessible" in caplog.text


def test_preparation_summary_labels_use_plain_text(
    make_main_window, dataset_dir: Path
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)

    assert win.preparation_panel.prep_summary_label.textFormat() == Qt.PlainText
    assert win.preparation_panel.rename_info_label.textFormat() == Qt.PlainText


def test_preparation_precheck_uses_start_worker_hook(
    make_main_window,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    monkeypatch.setattr(
        dataset_preparer.DatasetPreparer,
        "precheck",
        lambda _self: make_precheck(can_proceed=True),
    )
    calls: list[tuple[object, object, object]] = []

    def start_worker(worker, *, finished_slot=None, extra_slots=None) -> bool:
        calls.append((worker, finished_slot, extra_slots))
        return True

    panel = PreparationPanel(
        win.session, win.coordinator, win, start_worker=start_worker
    )
    panel.prepare_button.click()

    assert len(calls) == 1
    worker, finished_slot, extra_slots = calls[0]
    assert isinstance(worker, PreparationPrecheckWorker)
    assert finished_slot == panel._precheck_finished
    assert extra_slots == {}
    assert win.coordinator.is_thread_running() is False


def test_preparation_precheck_runs_heavy_read_off_ui_thread(
    make_main_window,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    qtbot,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    main_thread = threading.get_ident()
    precheck_threads: list[int] = []
    dialog_threads: list[int] = []
    dialog_tasks: list[WorkerTask] = []

    def fake_precheck(_self):
        precheck_threads.append(threading.get_ident())
        return make_precheck(
            can_proceed=False,
            rejected_exists=True,
            rename_mapping_readable=True,
            plan_readable=True,
        )

    def on_dialog(_precheck):
        dialog_threads.append(threading.get_ident())
        dialog_tasks.append(win.coordinator.active_task)
        return "cancel"

    monkeypatch.setattr(dataset_preparer.DatasetPreparer, "precheck", fake_precheck)
    panel = PreparationPanel(
        win.session, win.coordinator, win, precheck_dialog_hook=on_dialog
    )
    panel.prepare_button.click()

    qtbot.waitUntil(lambda: dialog_threads == [main_thread], timeout=3000)
    assert len(precheck_threads) == 1
    assert precheck_threads[0] != main_thread
    assert dialog_tasks == [WorkerTask.IDLE]
    assert win.coordinator.active_task is WorkerTask.IDLE
    qtbot.waitUntil(lambda: not win.coordinator.is_thread_running(), timeout=3000)


def test_preparation_blocked_when_analysis_stale_or_unreadable_mapping(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    qtbot,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)

    win.session.analysis_stale = True
    win.preparation_panel.prepare_button.click()
    assert modal_dialogs.recorded[-1][:2] == ("QMessageBox.warning", "Préparation refusée")

    win.session.analysis_stale = False
    monkeypatch.setattr(
        dataset_preparer.DatasetPreparer,
        "precheck",
        lambda self: make_precheck(
            can_proceed=False,
            rejected_exists=True,
            rename_mapping_readable=False,
            message="Mapping illisible.",
        ),
    )
    win.preparation_panel.prepare_button.click()
    qtbot.waitUntil(
        lambda: any(
            record[:2] == ("QMessageBox.critical", "Préparation refusée")
            for record in modal_dialogs.recorded
        ),
        timeout=3000,
    )
    assert modal_dialogs.recorded[-1] == (
        "QMessageBox.critical",
        "Préparation refusée",
        "Mapping illisible.",
    )
    qtbot.waitUntil(lambda: not win.coordinator.is_thread_running(), timeout=3000)


def test_preparation_keep_names_and_finished_states(
    make_main_window,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = make_report(
        source_path=dataset_dir,
        photos=(make_photo("a.jpg"), make_photo("b.jpg")),
    )
    win = make_main_window(exiftool_client=FakeExifToolClient())
    win.show()
    _install_complete_report(win, report)
    monkeypatch.setattr(
        metashape_launcher, "has_exploitable_preparation", lambda *_a, **_kw: True
    )
    monkeypatch.setattr(metashape_launcher, "is_project_open", lambda *_a, **_kw: False)

    win.preparation_panel.keep_names_checkbox.setChecked(True)
    assert not win.preparation_panel.dataset_name_edit.isEnabled()
    assert win.preparation_panel.prepare_button.text() == "Déplacer les rejets uniquement…"
    win.preparation_panel.keep_names_checkbox.setChecked(False)
    assert win.preparation_panel.dataset_name_edit.isEnabled()

    # 1. Exécution annulée : les sorties restent accessibles dans leurs espaces.
    cancelled_summary = make_preparation_summary(
        source_path=dataset_dir,
        prep_dir=dataset_dir / "_prep",
        operations=(
            make_operation(
                "a.jpg", "Accepted", "renamed", destination_relative_path="ds_01.jpg"
            ),
        ),
        is_cancelled=True,
    )
    win.preparation_panel._preparation_finished(cancelled_summary)
    # Les sorties non linéaires restent accessibles après une préparation annulée.
    win.go_to_space(3)
    assert win.report_panel.isVisible()
    assert win.exif_panel.isVisible()
    assert not win.metashape_panel.isVisible()
    win.go_to_space(2)
    assert win.preparation_panel.isVisible()
    assert win.metashape_panel.isVisible()
    assert win.preparation_panel.rename_info_label.isVisible()
    assert win.results_panel.gallery._path_overrides == {"a.jpg": "ds_01.jpg"}

    # 2. Reprise menée à terme : resynchronise le store et conserve les sorties accessibles.
    resume_summary = make_preparation_summary(
        source_path=dataset_dir,
        prep_dir=dataset_dir / "_prep",
        is_resume=True,
        operations=(
            make_operation(
                "a.jpg", "Accepted", "renamed", destination_relative_path="ds_01.jpg"
            ),
            make_operation(
                "b.jpg",
                "Rejected",
                "moved",
                destination_relative_path="_Rejected/b.jpg",
            ),
        ),
        is_cancelled=False,
    )
    win.preparation_panel._preparation_finished(resume_summary)
    assert win.session.store.status_of("a.jpg") == PhotoStatus.KEPT
    assert win.session.store.status_of("b.jpg") == PhotoStatus.REJECTED
    win.go_to_space(3)
    assert win.report_panel.isVisible()
    assert win.exif_panel.isVisible()
    assert not win.metashape_panel.isVisible()
    win.go_to_space(2)
    assert win.preparation_panel.isVisible()
    assert win.metashape_panel.isVisible()


def test_preparation_precheck_hook_and_permission_error_dialog(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    qtbot,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    win.show()
    _install_complete_report(win, report)

    launched: list[bool] = []

    def start_worker(worker, *, finished_slot=None, extra_slots=None) -> bool:
        if isinstance(worker, PreparationPrecheckWorker):
            worker.finished.connect(finished_slot)
            worker.run()
            return True
        launched.append(worker._resume)
        return True

    panel = PreparationPanel(
        win.session,
        win.coordinator,
        win,
        start_worker=start_worker,
        precheck_dialog_hook=lambda _pre: "resume",
    )
    monkeypatch.setattr(
        dataset_preparer.DatasetPreparer,
        "precheck",
        lambda self: make_precheck(
            can_proceed=False,
            rejected_exists=True,
            rename_mapping_readable=True,
            plan_readable=True,
        ),
    )
    panel.prepare_button.click()
    qtbot.waitUntil(lambda: launched == [True], timeout=3000)
    qtbot.waitUntil(lambda: not win.coordinator.is_thread_running(), timeout=3000)

    # Erreur d'archivage par permission → QMessageBox.exec() intercepté
    win.coordinator._active_task = WorkerTask.PREPARATION
    win.coordinator._fatal_error = (
        "La préparation a échoué : Archivage annulé : accès refusé lors de "
        "l'archivage de « _prep » (C:\\data\\_prep)."
    )
    win.preparation_panel._preparation_cancelled()
    assert win.coordinator.active_task is WorkerTask.IDLE
    assert modal_dialogs.recorded[-1][0] == "QMessageBox.exec"
    assert modal_dialogs.recorded[-1][1] == "Préparation en échec"


def test_archive_partial_details_reach_preparation_error_hook(
    make_main_window,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    qtbot,
) -> None:
    """Contrat : les détails de récupération d'un archivage partiel atteignent le hook d'erreur."""
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    captured: dict[str, Any] = {}
    errors: list[str] = []

    def start_worker(worker, *, finished_slot=None, extra_slots=None) -> bool:
        if isinstance(worker, PreparationPrecheckWorker):
            worker.finished.connect(finished_slot)
            worker.run()
            return True
        captured.update(finished_slot=finished_slot, extra_slots=extra_slots)
        return True

    panel = PreparationPanel(
        win.session,
        win.coordinator,
        win,
        start_worker=start_worker,
        precheck_dialog_hook=lambda _pre: "resume",
        error_dialog_hook=errors.append,
    )
    monkeypatch.setattr(
        dataset_preparer.DatasetPreparer,
        "precheck",
        lambda self: make_precheck(
            can_proceed=False,
            rejected_exists=True,
            rename_mapping_readable=True,
            plan_readable=True,
        ),
    )
    panel.prepare_button.click()
    qtbot.waitUntil(lambda: "extra_slots" in captured, timeout=3000)
    qtbot.waitUntil(lambda: not win.coordinator.is_thread_running(), timeout=3000)

    details = {
        "planned": [("C:/data/_Rejected", "C:/data/_Rejected_old")],
        "done": [("C:/data/_Rejected", "C:/data/_Rejected_old")],
        "rollback_errors": ["C:/data/_Rejected_old → C:/data/_Rejected"],
    }
    captured["extra_slots"]["archive_partial_details"](details)
    win.coordinator._active_task = WorkerTask.PREPARATION
    win.coordinator._fatal_error = "La préparation a échoué : archivage partiel"
    panel._preparation_cancelled()

    assert len(errors) == 1
    assert "Renommages prévus" in errors[0]
    assert "Renommages effectués" in errors[0]
    assert "Échecs de restauration" in errors[0]
    assert "C:/data/_Rejected_old" in errors[0]


def test_archive_partial_native_dialog_contains_recovery_details(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contrat : le dialogue natif d'échec d'archivage expose les chemins de récupération."""
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    detailed: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "setDetailedText",
        lambda _box, text: detailed.append(text),
    )
    details = {
        "planned": [("C:/data/_Rejected", "C:/data/_Rejected_old")],
        "done": [("C:/data/_Rejected", "C:/data/_Rejected_old")],
        "rollback_errors": ["C:/data/_Rejected_old → C:/data/_Rejected"],
    }
    win.preparation_panel._on_archive_partial_details(details)
    win.coordinator._active_task = WorkerTask.PREPARATION
    win.coordinator._fatal_error = "La préparation a échoué : archivage partiel"

    win.preparation_panel._preparation_cancelled()

    assert modal_dialogs.recorded[-1][0] == "QMessageBox.exec"
    assert len(detailed) == 1
    assert "Renommages prévus" in detailed[0]
    assert "Renommages effectués" in detailed[0]
    assert "Échecs de restauration" in detailed[0]
    assert "C:/data/_Rejected_old" in detailed[0]


def test_preparation_name_live_preview_and_validation(make_main_window, dataset_dir: Path) -> None:
    report = make_report(
        source_path=dataset_dir,
        photos=(make_photo("a.jpg"), make_photo("b.jpg")),
        default_dataset_name="chantier_A",
    )
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    panel = win.preparation_panel

    help_text = panel.prep_help_label.text()
    assert panel.prep_help_label.textFormat() == Qt.RichText
    assert "Déplace les photographies rejetées et non exploitables vers _Rejected/, puis " in help_text
    assert "renomme les photographies conservées selon le nom ci-dessus." in help_text
    assert "Aperçu : chantier_A_01.jpg … chantier_A_02.jpg" in help_text
    assert help_text.index("nom ci-dessus.") < help_text.index("Aperçu :")
    assert "Exemple" not in help_text
    panel.dataset_name_edit.setText("-invalide")
    assert "Nom invalide" in panel.prep_help_label.text()
    assert not panel.prepare_button.isEnabled()
    assert "invalide" in panel.prepare_button.toolTip().lower()

    panel.dataset_name_edit.setText("ok")
    assert "Aperçu : ok_01.jpg … ok_02.jpg" in panel.prep_help_label.text()
    assert panel.prepare_button.isEnabled()
    assert panel.prepare_button.toolTip() == ""

    # Numéro de départ : aperçu live et élargissement sur le dernier numéro.
    assert panel.start_index_label.text() == "Numérotation de départ :"
    assert panel.start_index_label.toolTip() == (
        "Numéro attribué à la première photographie renommée."
    )
    assert panel.start_index() == 1
    assert panel.start_index_spin.alignment() == Qt.AlignCenter
    panel.start_index_spin.setValue(5)
    assert panel.start_index() == 5
    assert "Aperçu : ok_05.jpg … ok_06.jpg" in panel.prep_help_label.text()
    panel.start_index_spin.setValue(0)
    assert "Aperçu : ok_00.jpg … ok_01.jpg" in panel.prep_help_label.text()
    panel.start_index_spin.setValue(99)
    assert "Aperçu : ok_099.jpg … ok_100.jpg" in panel.prep_help_label.text()
    assert panel.prepare_button.isEnabled()
    panel.start_index_spin.setValue(1)
    assert "Aperçu : ok_01.jpg … ok_02.jpg" in panel.prep_help_label.text()

    panel.keep_names_checkbox.setChecked(True)
    assert not panel.dataset_name_edit.isEnabled()
    assert not panel.start_index_spin.isEnabled()
    assert "Aperçu" not in panel.prep_help_label.text()
    assert "garderont les noms actuels" in panel.prep_help_label.text()
    assert panel.prepare_button.text() == "Déplacer les rejets uniquement…"
    panel.keep_names_checkbox.setChecked(False)
    assert panel.dataset_name_edit.isEnabled()
    assert panel.start_index_spin.isEnabled()
    assert "Aperçu : ok_01.jpg … ok_02.jpg" in panel.prep_help_label.text()

    # Réinitialisation (nouvelle analyse) : le numéro de départ revient à 1.
    panel.start_index_spin.setValue(42)
    panel.reset()
    assert panel.start_index() == 1
    assert panel.start_index_spin.isEnabled()


def test_preparation_start_index_spin_visible_under_app_stylesheet(
    make_main_window, dataset_dir: Path, qt_app
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    win.resize(1280, 768)
    win.show()
    win.go_to_space(2)
    for _ in range(8):
        qt_app.processEvents()

    spin = win.preparation_panel.start_index_spin
    edit = spin.lineEdit()
    # Régression : ButtonSymbols.NoButtons combiné au padding de la feuille de
    # style applicative réduisait le QLineEdit interne à 1 px (valeur invisible).
    assert edit.width() > 1
    assert edit.width() >= spin.width() // 2
    assert edit.isVisible()
    assert edit.text() == "1"
    # Champs nom et numérotation de même hauteur réduite (34 px, centrés).
    assert win.preparation_panel.dataset_name_edit.height() == spin.height() == 34
    # Texte d'aide aligné à gauche sur les libellés : pas de padding QSS (qui
    # décale le RichText d'environ 3 px), espacement haut par marges de contenu.
    help_label = win.preparation_panel.prep_help_label
    assert help_label.contentsMargins().left() == 0
    assert help_label.contentsMargins().top() == 12
    assert "padding" not in help_label.styleSheet()
    # Interlignes de la grille resserrés à 4 px (écarts de lignes égaux à 29 px).
    layout = win.preparation_panel.layout()
    assert isinstance(layout, QGridLayout)
    assert layout.verticalSpacing() == 4
    win.close()


def test_preparation_precheck_dialog_wordwrap_tooltip_and_conditional_help(
    make_main_window, monkeypatch: pytest.MonkeyPatch
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    panel = win.preparation_panel
    captured: list[dict[str, Any]] = []

    def fake_exec(dialog) -> int:
        captured.append(
            {
                "labels": dialog.findChildren(QLabel),
                "buttons": {b.text(): b for b in dialog.findChildren(QPushButton)},
            }
        )
        return 0

    monkeypatch.setattr(QDialog, "exec", fake_exec)

    disabled = make_precheck(
        can_proceed=False,
        rejected_exists=True,
        rename_mapping_readable=True,
        plan_readable=False,
        message="Conflit",
    )
    assert panel._precheck_dialog(disabled) == "cancel"
    first = captured[-1]
    assert all(label.wordWrap() for label in first["labels"])
    resume = first["buttons"]["Reprendre"]
    assert not resume.isEnabled()
    assert resume.toolTip()
    first_text = " ".join(label.text() for label in first["labels"])
    assert "indisponible" in first_text
    assert "continue les opérations" not in first_text

    enabled = make_precheck(
        can_proceed=False,
        rejected_exists=True,
        rename_mapping_readable=True,
        plan_readable=True,
        message="Conflit",
    )
    assert panel._precheck_dialog(enabled) == "cancel"
    second = captured[-1]
    resume2 = second["buttons"]["Reprendre"]
    assert resume2.isEnabled()
    assert resume2.toolTip()
    assert "continue les opérations" in " ".join(label.text() for label in second["labels"])


def test_preparation_flow_keeps_panels_locked_until_preview_and_aborts_cleanly(
    make_main_window,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    qtbot,
) -> None:
    """Contrat : le flux de précontrôle verrouille les panneaux jusqu'à l'aperçu puis les réarme."""
    report = make_report(
        source_path=dataset_dir,
        photos=(make_photo("a.jpg"),),
        default_dataset_name="dataset",
    )
    win = make_main_window(exiftool_client=FakeExifToolClient())
    win.show()
    _install_complete_report(win, report)
    win.source_panel.folder_edit.setText(str(dataset_dir))
    win.source_panel.stop_scan_timer()

    operations = (
        SimpleNamespace(
            status="Accepted",
            source_relative_path="a.jpg",
            destination_relative_path="dataset_01.jpg",
            preflight_result="ready",
            preflight_error=None,
        ),
        SimpleNamespace(
            status="Accepted",
            source_relative_path="b.jpg",
            destination_relative_path="dataset_02.jpg",
            preflight_result="failed_io",
            preflight_error="disque plein",
        ),
    )
    monkeypatch.setattr(
        dataset_preparer.DatasetPreparer,
        "precheck",
        lambda self: make_precheck(can_proceed=True),
    )
    build_plan_calls: list[dict[str, Any]] = []

    def fake_build_plan(self, name, decisions, *, keep_names=False, start_index=1):
        build_plan_calls.append(
            {"name": name, "keep_names": keep_names, "start_index": start_index}
        )
        return make_preparation_plan(
            source_path=dataset_dir,
            dataset_name="dataset",
            operations=cast(Any, operations),
        )

    monkeypatch.setattr(dataset_preparer.DatasetPreparer, "build_plan", fake_build_plan)
    captured: dict[str, Any] = {}

    def fake_question(_parent, title, text, *_args, **_kwargs):
        captured["title"] = title
        captured["text"] = text
        captured["progress_visible"] = not win.preparation_panel.prep_progress_bar.isHidden()
        captured["preview_stage"] = win.preparation_panel.prep_stage_label.text()
        captured["analysis_progress_hidden"] = win.progress_panel.isHidden()
        captured["status_text"] = win.status_message_label.text()
        captured["prepare_text"] = win.preparation_panel.prepare_button.text()
        captured["inputs_locked"] = (
            not win.preparation_panel.dataset_name_edit.isEnabled()
            and not win.preparation_panel.keep_names_checkbox.isEnabled()
            and not win.preparation_panel.start_index_spin.isEnabled()
        )
        captured["settings_locked"] = not win.source_panel.settings_button.isEnabled()
        captured["exif_locked"] = not win.exif_panel.exif_export_button.isEnabled()
        captured["flow_active"] = win.preparation_panel.in_precheck_flow
        return QMessageBox.No

    monkeypatch.setattr(QMessageBox, "question", fake_question)
    win.preparation_panel.start_index_spin.setValue(7)
    win.preparation_panel.prepare_button.click()
    qtbot.waitUntil(
        lambda: "text" in captured and win.preparation_panel.prepare_button.isEnabled(),
        timeout=3000,
    )

    assert captured["title"] == "Aperçu de la préparation"
    assert "a.jpg → dataset_01.jpg" in captured["text"]
    assert "b.jpg : failed_io (disque plein)" in captured["text"]
    assert "Numérotation : de 7 à 8" in captured["text"]
    assert build_plan_calls == [{"name": "dataset", "keep_names": False, "start_index": 7}]
    assert captured["progress_visible"] is True
    assert captured["preview_stage"] == "Précontrôle de la préparation…"
    assert captured["analysis_progress_hidden"] is True
    assert captured["status_text"] == "Précontrôle de la préparation en cours…"
    assert captured["prepare_text"] == "Précontrôle en cours…"
    assert captured["inputs_locked"] is True
    assert captured["settings_locked"] is True
    assert captured["exif_locked"] is True
    assert captured["flow_active"] is True

    # Après refus de l'aperçu : flux terminé, contrôles et progression réarmés.
    assert win.preparation_panel.in_precheck_flow is False
    assert win.preparation_panel.prepare_button.text() == "Déplacer les rejets et renommer…"
    assert win.preparation_panel.dataset_name_edit.isEnabled()
    assert win.preparation_panel.keep_names_checkbox.isEnabled()
    assert win.preparation_panel.start_index_spin.isEnabled()
    assert win.source_panel.settings_button.isEnabled()
    assert win.exif_panel.exif_export_button.isEnabled()
    assert win.preparation_panel.prep_progress_bar.isHidden()
    assert win.progress_panel.isHidden()
    assert win.coordinator.active_task is WorkerTask.IDLE
    qtbot.waitUntil(lambda: not win.coordinator.is_thread_running(), timeout=3000)


def test_preparation_summary_anomaly_counter_traceability_status_and_resume(
    make_main_window, dataset_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    panel = win.preparation_panel
    statuses: list[tuple[str, object]] = []
    panel.status_message.connect(lambda msg, tip: statuses.append((msg, tip)))
    opened: list[QUrl] = []

    def fake_open(url: QUrl) -> bool:
        opened.append(url)
        return True

    monkeypatch.setattr(QDesktopServices, "openUrl", fake_open)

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
    )
    panel._preparation_finished(summary)
    text = panel.prep_summary_label.text()
    assert "Opérations à examiner :" in text
    assert "img_24.jpg" not in text
    assert "et 5 autre(s)" in text
    assert str(dataset_dir / "_prep") in text
    assert "anomalies" in statuses[-1][0]
    assert panel.prepare_button.text() == "Déplacer les rejets et renommer…"
    assert panel.prep_summary_scroll.isHidden() is False
    assert panel.after_prep_row.isHidden() is False
    assert panel.prep_mapping_label.isHidden() is False
    assert "rename_mapping.csv" in panel.prep_mapping_label.toolTip()
    panel.prep_summary_label.clicked.emit()
    assert len(opened) == 1
    assert Path(opened[0].toLocalFile()) == dataset_dir / "_prep"
    panel.prep_mapping_label.clicked.emit()
    assert len(opened) == 2
    assert Path(opened[-1].toLocalFile()) == dataset_dir / "_prep" / "rename_mapping.csv"
    assert not hasattr(panel, "outputs_button")

    cancelled = make_preparation_summary(
        source_path=dataset_dir,
        prep_dir=dataset_dir / "_prep",
        operations=ops[:1],
        is_cancelled=True,
    )
    panel._preparation_finished(cancelled)
    assert panel.prepare_button.text() == "Reprendre la préparation…"
    assert panel.dataset_name_edit.isEnabled()
    assert panel.keep_names_checkbox.isEnabled()
    assert "interrompue" in statuses[-1][0]

    resumed = make_preparation_summary(
        source_path=dataset_dir,
        prep_dir=dataset_dir / "_prep",
        is_resume=True,
        operations=(
            make_operation(
                "a.jpg",
                "Accepted",
                "renamed",
                destination_relative_path="dataset_01.jpg",
            ),
        ),
        is_cancelled=False,
    )
    panel._preparation_finished(resumed)
    assert panel.prepare_button.text() == "Déplacer les rejets et renommer…"
