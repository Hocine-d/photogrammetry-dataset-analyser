"""Contrats du parcours métier de ``MainWindow`` (espaces « Explorer et trier »
et « Appliquer les rejets et renommer »).

Invariants protégés :
- cycle d'analyse (dossiers absents/vides, annulation avec erreur critique,
  rapport partiel refusé/accepté, résolution des doublons) ;
- signaux de l'espace « Explorer et trier » : verrouillage ``UNUSABLE``,
  compteurs et filtre de groupe piloté depuis le tableau de bord ;
- parcours non linéaire : sorties disponibles après analyse, lecture seule
  après préparation (verrou ``prepared``/``stale``), reprise après annulation,
  alertes d'obsolescence et bouton de relance.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox

from core.models import PhotoStatus, ReadResult, Severity
from gui.worker_runner import WorkerTask
from tests.conftest import FakeExifToolClient, ModalDialogController
from tests.factories import (
    make_finding,
    make_operation,
    make_photo,
    make_preparation_summary,
    make_report,
)
from tests.gui.main_window_helpers import _install_complete_report
from tests.gui.results_view_helpers import column_position


def test_start_analysis_missing_and_empty_folder_warnings(
    make_main_window,
    modal_dialogs: ModalDialogController,
    tmp_path: Path,
    dataset_dir: Path,
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())

    missing = tmp_path / "absent"
    win.source_panel.folder_edit.setText(str(missing))
    win.source_panel.stop_scan_timer()
    win._start_analysis()
    assert win.source_panel.candidate_label.text() == "Dossier introuvable."
    assert modal_dialogs.recorded[-1][0] == "QMessageBox.warning"

    win.source_panel.folder_edit.setText(str(dataset_dir))
    win.source_panel.stop_scan_timer()
    win._start_analysis()
    assert modal_dialogs.recorded[-1][0] == "QMessageBox.information"


def test_analysis_cancelled_with_fatal_error_shows_critical_modal(
    make_main_window, modal_dialogs: ModalDialogController
) -> None:
    """Contrat : une annulation avec erreur fatale clôture la tâche et affiche la modale critique."""
    win = make_main_window(exiftool_client=FakeExifToolClient())
    win.show()
    win.progress_panel.begin(stage="Lecture…")
    win.coordinator._active_task = WorkerTask.ANALYSIS
    win.coordinator._on_worker_error("L'analyse a échoué : erreur critique")

    win._analysis_cancelled()

    assert win.coordinator.active_task is WorkerTask.IDLE
    assert not win.progress_panel.isVisible()
    assert modal_dialogs.recorded[-1][:2] == ("QMessageBox.critical", "Analyse en échec")


def test_partial_report_rejected_and_accepted(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
) -> None:
    """Contrat : un rapport partiel refusé n'ouvre rien ; accepté, il charge le parcours."""
    win = make_main_window(exiftool_client=FakeExifToolClient())
    win.show()
    partial = make_report(
        source_path=dataset_dir,
        photos=(make_photo("a.jpg"), make_photo("b.jpg")),
        is_partial=True,
    )

    modal_dialogs.question_result = QMessageBox.No
    win._analysis_finished(partial)
    assert win.session.report is None
    assert not win.results_panel.isVisible()
    assert not win.header_dataset_label.isVisible()
    assert "rapport partiel rejeté" in win.status_message_label.text()

    modal_dialogs.question_result = QMessageBox.Yes
    win._analysis_finished(partial)
    assert win.session.report is partial
    assert win.space_stack.currentIndex() == 0
    assert win.dashboard.isVisible()
    assert not win.results_panel.isHidden()
    win.go_to_space(1)
    assert win.results_panel.isVisible()
    win.go_to_space(2)
    assert win.preparation_panel.isVisible()
    assert win.header_dataset_label.isVisible()
    assert not win.session.duplicates.resolved


def test_duplicate_resolution_hides_copies_locks_view_and_survives_clear(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
) -> None:
    """Contrat : les doublons rejetés sont masqués, gelés en vue Doublons et préservés à l'effacement."""
    p1 = make_photo("orig.jpg", size_bytes=100, sha256_full="deadbeef")
    p2 = make_photo("orig (1).jpg", size_bytes=100, sha256_full="deadbeef")
    p3 = make_photo("other.jpg", size_bytes=120)
    finding = make_finding(
        rule_id="duplicate_exact",
        severity=Severity.AVERTISSEMENT,
        affected=("orig.jpg", "orig (1).jpg"),
    )
    report = make_report(
        source_path=dataset_dir,
        photos=(p1, p2, p3),
        findings=(finding,),
    )

    win = make_main_window(exiftool_client=FakeExifToolClient())
    win.show()
    modal_dialogs.question_result = QMessageBox.Yes

    win._analysis_finished(report)

    assert win.session.duplicates.resolved
    assert win.session.duplicates.keepers == frozenset({"orig.jpg"})
    assert win.session.duplicates.rejected == frozenset({"orig (1).jpg"})
    assert win.session.store.status_of("orig (1).jpg") == PhotoStatus.REJECTED
    assert win.results_panel.proxy.rowCount() == 2  # copie masquée
    assert "dont doublons : 1" in win.status_summary_label.text()

    # Vue Doublons résolus : rejet en lot gelé
    idx_dup = win.results_panel.filter_bar.rule.findData("duplicate_exact")
    assert idx_dup >= 0
    win.results_panel.filter_bar.rule.setCurrentIndex(idx_dup)
    assert win.results_panel.proxy.rejections_locked
    assert not win.results_panel.reject_filtered_button.isEnabled()

    win.results_panel.filter_bar.reset_filters()
    assert not win.results_panel.proxy.rejections_locked

    # Rejeter manuellement other.jpg puis effacer les rejets : la copie reste rejetée.
    row_other = win.results_panel.model.row_of("other.jpg")
    reject_column = column_position(win.results_panel.model, "reject")
    win.results_panel.model.setData(
        win.results_panel.model.index(row_other, reject_column),
        Qt.Checked,
        Qt.CheckStateRole,
    )
    assert win.session.store.status_of("other.jpg") == PhotoStatus.REJECTED

    win.results_panel._clear_rejections()
    assert win.session.store.status_of("other.jpg") == PhotoStatus.TO_REVIEW
    assert win.session.store.status_of("orig (1).jpg") == PhotoStatus.REJECTED


def test_results_panel_signals_unusable_lock_and_group_filter(
    make_main_window, dataset_dir: Path
) -> None:
    """Contrat : ``UNUSABLE`` reste verrouillé et le filtre de groupe du tableau de bord bascule l'état."""
    p_ok = make_photo("ok.jpg", format="JPEG", camera_make="Sony", camera_model="A7R4")
    p_bad = make_photo(
        "bad.jpg",
        read_result=ReadResult.UNREADABLE,
        read_error="tronqué",
        format=None,
        width_raw=None,
        height_raw=None,
    )
    report = make_report(source_path=dataset_dir, photos=(p_ok, p_bad))

    win = make_main_window(exiftool_client=FakeExifToolClient())
    win.show()
    _install_complete_report(win, report)

    assert win.session.store.status_of("bad.jpg") == PhotoStatus.UNUSABLE
    assert win.preparation_panel.prepare_button.isEnabled()

    # Bascule sur bad.jpg bloquée (UNUSABLE verrouillé)
    reject_column = column_position(win.results_panel.model, "reject")
    bad_row = win.results_panel.model.row_of("bad.jpg")
    assert not win.results_panel.model.setData(
        win.results_panel.model.index(bad_row, reject_column),
        Qt.Checked,
        Qt.CheckStateRole,
    )
    assert win.session.store.status_of("bad.jpg") == PhotoStatus.UNUSABLE

    # Rejet sur ok.jpg met à jour store + status_summary_label
    ok_row = win.results_panel.model.row_of("ok.jpg")
    assert win.results_panel.model.setData(
        win.results_panel.model.index(ok_row, reject_column),
        Qt.Checked,
        Qt.CheckStateRole,
    )
    assert win.session.store.status_of("ok.jpg") == PhotoStatus.REJECTED
    assert "Rejetées : 1" in win.status_summary_label.text()

    # Filtre groupe émis par le tableau de bord global (espace Analyse et vue
    # globale) : redirige vers Explorer & Trier, puis un re-clic retire le filtre.
    win.go_to_space(0)
    assert win.current_space == 0
    assert win.dashboard.isVisible()
    win.dashboard.group_requested.emit("format", "JPEG", "JPEG")
    assert win.current_space == 1
    assert win.results_panel.proxy.group_filter == ("format", "JPEG")
    assert win.results_panel.group_chip.isVisible()

    win.dashboard.group_requested.emit("format", "JPEG", "JPEG")
    assert win.current_space == 1
    assert win.results_panel.proxy.group_filter is None
    assert not win.results_panel.group_chip.isVisible()


def test_outputs_available_after_analysis_and_exif_visual_separation(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contrat : sorties accessibles dès l'analyse et export GPS isolé des suppressions EXIF."""
    report = make_report(
        source_path=dataset_dir,
        photos=(make_photo("a.jpg"),),
        default_dataset_name="dataset",
    )
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    win.show()
    assert win.space_stack.currentIndex() == 0
    win.go_to_space(3)
    assert win.space_stack.currentIndex() == 3

    assert win.report_panel.isVisible()
    assert win.exif_panel.isVisible()
    assert not win.metashape_panel.isVisible()
    assert win.report_panel.export_button.isEnabled()
    assert win.exif_panel.exif_export_button.isEnabled()
    assert win.exif_panel.exif_gps_perimeter_label.text() == (
        "Coordonnées GPS de toutes les photographies à la racine"
    )
    assert win.exif_panel.exif_safe_section.objectName() == "exifSafeSection"
    assert win.exif_panel.exif_danger_section.objectName() == "exifDangerSection"
    assert win.exif_panel.exif_safe_section.isAncestorOf(
        win.exif_panel.exif_export_button
    )
    assert not win.exif_panel.exif_danger_section.isAncestorOf(
        win.exif_panel.exif_export_button
    )
    assert win.exif_panel.exif_danger_section.isAncestorOf(
        win.exif_panel.exif_strip_gps_button
    )
    assert win.exif_panel.exif_danger_section.isAncestorOf(
        win.exif_panel.exif_strip_all_button
    )
    assert win.exif_panel.exif_danger_section.isAncestorOf(
        win.exif_panel.exif_info_label
    )
    assert not win.exif_panel.exif_progress_row.isAncestorOf(
        win.exif_panel.exif_info_label
    )
    assert "sauvegarde avant" in win.exif_panel.exif_info_label.text()
    assert win.exif_panel.exif_danger_container.layout().contentsMargins().top() == 17

    win.go_to_space(2)
    assert win.preparation_panel.isVisible()
    assert win.metashape_panel.isVisible()
    win.go_to_space(3)

    started: list[str] = []

    def fake_start(_task, worker, *_a, **_kw) -> bool:
        started.append(worker._operation)
        return True

    monkeypatch.setattr(win.coordinator, "start", fake_start)
    modal_dialogs.question_result = QMessageBox.Yes
    win.exif_panel.exif_export_button.click()
    assert started == ["export_gps"]


def test_prepared_states_lock_explorer_read_only_and_update_perimeter(
    make_main_window, dataset_dir: Path
) -> None:
    """Contrat : les états préparés verrouillent Explorer en lecture seule et ajustent le périmètre GPS."""
    report = make_report(
        source_path=dataset_dir,
        photos=(make_photo("a.jpg"), make_photo("b.jpg")),
        default_dataset_name="dataset",
    )
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    win.show()
    ops = (
        make_operation(
            "a.jpg", "Accepted", "renamed", destination_relative_path="dataset_01.jpg"
        ),
        make_operation(
            "b.jpg", "Rejected", "moved", destination_relative_path="_Rejected/b.jpg"
        ),
    )
    summary = make_preparation_summary(
        source_path=dataset_dir,
        prep_dir=dataset_dir / "_prep",
        operations=ops,
        is_cancelled=False,
    )
    win.preparation_panel._preparation_finished(summary)
    win.go_to_space(1)

    state = win._workflow_state
    assert state is not None
    assert state.dataset_state == "prepared"
    proxy = win.results_panel.proxy
    assert proxy.lock_reason == "prepared"
    assert proxy.rejections_locked is True
    assert win.results_panel.readonly_banner_label.isVisible()
    assert "Préparation effectuée" in win.results_panel.readonly_banner_label.text()
    assert "verrouillée" in win.results_panel.readonly_banner_label.text()
    assert not win.results_panel.reject_all_button.isEnabled()
    assert not win.results_panel.clear_rejections_button.isEnabled()
    assert not win.results_panel.reject_filtered_button.isEnabled()
    assert "Préparation effectuée" in win.results_panel.reject_all_button.toolTip()
    assert "Préparation effectuée" in win.results_panel.clear_rejections_button.toolTip()
    assert "Préparation effectuée" in win.results_panel.reject_filtered_button.toolTip()
    assert win.preparation_panel.after_prep_row.isHidden() is False
    assert win.preparation_panel.prep_mapping_label.isHidden() is False
    assert not hasattr(win.preparation_panel, "outputs_button")

    row = win.results_panel.model.row_of("a.jpg")
    reject_column = column_position(win.results_panel.model, "reject")
    proxy_index = proxy.mapFromSource(
        win.results_panel.model.index(row, reject_column)
    )
    assert proxy_index.isValid()
    assert not (proxy.flags(proxy_index) & Qt.ItemIsUserCheckable)
    assert not proxy.setData(proxy_index, Qt.Checked, Qt.CheckStateRole)
    assert "Préparation effectuée" in proxy.data(proxy_index, Qt.ToolTipRole)
    win.results_panel._set_rejection(["a.jpg"], True)
    assert win.session.store.status_of("a.jpg") == PhotoStatus.TO_REVIEW
    # La compatibilité ne confond pas un verrou prepared avec la vue Doublons.
    proxy.set_rejections_locked(False)
    assert proxy.lock_reason == "prepared"
    win.results_panel.reset_duplicate_filters()
    assert proxy.lock_reason == "prepared"

    assert not win.preparation_panel.prepare_button.isEnabled()
    assert "déjà effectuée" in win.preparation_panel.prepare_button.toolTip()
    assert win.exif_panel.exif_gps_perimeter_label.text() == (
        "Photos conservées à la racine"
    )
    assert win.report_panel.export_button.isEnabled()
    assert win.report_panel.stale_warning_label.isHidden()
    assert win.exif_panel.exif_alert_label.isHidden()
    assert win.metashape_panel.metashape_alert_label.isHidden()

    failed_summary = make_preparation_summary(
        source_path=dataset_dir,
        prep_dir=dataset_dir / "_prep",
        operations=(
            ops[0],
            make_operation(
                "b.jpg",
                "Accepted",
                "failed_io",
                operation_error="disque plein",
            ),
        ),
        is_cancelled=False,
    )
    win.preparation_panel._preparation_finished(failed_summary)
    assert win._workflow_state.dataset_state == "prepared_with_anomalies"
    assert win.results_panel.proxy.lock_reason == "prepared"
    assert not win.preparation_panel.prepare_button.isEnabled()


def test_cancelled_preparation_unlocks_explorer_and_keeps_resume_cue(
    make_main_window, dataset_dir: Path
) -> None:
    """Contrat : une préparation annulée déverrouille Explorer et conserve l'action de reprise."""
    report = make_report(
        source_path=dataset_dir,
        photos=(make_photo("a.jpg"),),
        default_dataset_name="dataset",
    )
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    win.show()
    cancelled = make_preparation_summary(
        source_path=dataset_dir,
        prep_dir=dataset_dir / "_prep",
        operations=(
            make_operation(
                "a.jpg",
                "Accepted",
                "renamed",
                destination_relative_path="dataset_01.jpg",
            ),
        ),
        is_cancelled=True,
    )
    win.preparation_panel._preparation_finished(cancelled)

    assert win._workflow_state.dataset_state == "preparation_cancelled"
    assert win.results_panel.proxy.lock_reason is None
    assert win.results_panel.proxy.rejections_locked is False
    assert win.results_panel.readonly_banner_label.isHidden()
    assert win.results_panel.reject_all_button.isEnabled()
    assert win.preparation_panel.prepare_button.isEnabled()
    assert win.preparation_panel.prepare_button.text() == "Reprendre la préparation…"
    assert win.exif_panel.exif_gps_perimeter_label.text() == (
        "Coordonnées GPS de toutes les photographies à la racine"
    )


def test_stale_after_keep_names_preparation_alerts_and_relaunch_button(
    make_main_window,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contrat : une analyse obsolète verrouille Explorer, affiche les alertes et protège la relance."""
    report = make_report(
        source_path=dataset_dir,
        photos=(make_photo("a.jpg"),),
        default_dataset_name="dataset",
    )
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    win.show()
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
    assert win._workflow_state.dataset_state == "prepared"

    win.go_to_space(1)
    win._mark_analysis_stale()

    state = win._workflow_state
    assert state.dataset_state == "stale"
    assert state.prepared_with_keep_names is True
    assert win.session.analysis_stale is True
    assert win.results_panel.proxy.lock_reason == "stale"
    assert win.results_panel.readonly_banner_label.isVisible()
    assert "Analyse obsolète" in win.results_panel.readonly_banner_label.text()
    assert not win.preparation_panel.prepare_button.isEnabled()
    assert win.report_panel.export_button.isEnabled()
    win.go_to_space(3)
    assert win.report_panel.stale_warning_label.isVisible()
    assert "Analyse obsolète" in win.report_panel.stale_warning_label.text()
    assert win.exif_panel.exif_gps_perimeter_label.text() == (
        "Photos conservées à la racine"
    )
    win.go_to_space(3)
    assert win.exif_panel.exif_alert_label.isVisible()
    assert "noms conservés" in win.exif_panel.exif_alert_label.text()
    assert "Metashape" in win.exif_panel.exif_alert_label.text()
    win.go_to_space(2)
    assert win.preparation_panel.isVisible()
    assert win.metashape_panel.isVisible()
    assert win.metashape_panel.metashape_alert_label.isVisible()
    assert "noms conservés" in win.metashape_panel.metashape_alert_label.text()
    assert "Metashape" in win.metashape_panel.metashape_alert_label.text()

    assert win.relaunch_analysis_button.isVisible()
    assert win.relaunch_analysis_button.text() == "Relancer l'analyse"
    assert win.relaunch_analysis_button.isEnabled()
    assert win.relaunch_analysis_button.toolTip() == ""
    assert "Analyse obsolète" in win.results_panel.reject_all_button.toolTip()
    assert "Analyse obsolète" in win.results_panel.clear_rejections_button.toolTip()
    assert "Analyse obsolète" in win.results_panel.reject_filtered_button.toolTip()

    # Pendant un worker (ex. export GPS EXIF en analyse obsolète), le bouton
    # de relance est verrouillé avec sa raison : aucun clic actif sans effet.
    win.coordinator.busy_changed.emit(WorkerTask.EXIF)
    assert not win.relaunch_analysis_button.isEnabled()
    assert "cours" in win.relaunch_analysis_button.toolTip()
    assert not win.results_panel.reject_all_button.isEnabled()
    assert win.results_panel.reject_all_button.toolTip()
    win.coordinator.busy_changed.emit(WorkerTask.IDLE)
    assert win.relaunch_analysis_button.isEnabled()
    assert win.relaunch_analysis_button.toolTip() == ""

    launched: list[object] = []
    monkeypatch.setattr(win, "_start_analysis", lambda folder=None: launched.append(folder))
    win.relaunch_analysis_button.click()
    assert launched == [dataset_dir]


def test_report_default_output_dir_uses_config_key(
    make_main_window,
    default_cfg,
    dataset_dir: Path,
) -> None:
    cfg = copy.deepcopy(default_cfg)
    cfg["report"]["default_output_dir"] = "exports_perso"
    win = make_main_window(cfg, exiftool_client=FakeExifToolClient())
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    _install_complete_report(win, report)

    assert not win.report_panel.isHidden()
    assert win.report_panel.output_dir_edit.text() == str(dataset_dir / "exports_perso")
