"""Tests complémentaires de ``gui/main_window.py`` (sans redondance avec les contrats)."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QDialog, QMessageBox

from core import dataset_scanner
from core.duplicates import EMPTY_DUPLICATE_PLAN
from core.models import PhotoStatus, Severity
from gui import APP_STYLESHEET
from gui.metashape_panel import MetashapePanel
from gui.progress_panel import ProgressPanel
from gui.results_panel import ResultsPanel
from gui.worker_runner import WorkerTask
from gui.workers import AnalysisWorker
from tests.factories import (
    make_duplicate_group_plan,
    make_duplicate_plan,
    make_finding,
    make_photo,
    make_preparation_summary,
    make_report,
)


class _FakeSettingsDialog:
    """Double léger de ``SettingsDialog`` pour contrôler ``exec()`` et ``config()``."""

    def __init__(
        self,
        result: int,
        returned_config: Mapping[str, Any] | None = None,
    ) -> None:
        self.result = result
        self.returned_config = returned_config
        self.received: list[tuple[Mapping[str, Any], object]] = []

    def factory(self, config: Mapping[str, Any], parent: object) -> _FakeSettingsDialog:
        self.received.append((config, parent))
        return self

    def exec(self) -> int:
        return self.result

    def config(self) -> dict[str, Any]:
        assert self.returned_config is not None
        return copy.deepcopy(dict(self.returned_config))


# ---------------------------------------------------------------------------
# 1. Initialisation détaillée de la fenêtre et barre de statut
# ---------------------------------------------------------------------------


def test_window_metadata_initial_session_and_metashape_detect(
    make_main_window,
    default_cfg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detect_calls: list[bool] = []
    monkeypatch.setattr(MetashapePanel, "detect", lambda _self: detect_calls.append(True))

    source_cfg = copy.deepcopy(default_cfg)
    window = make_main_window(
        source_cfg,
        exiftool_client=fake_exiftool_client,
        detect_metashape=True,
    )
    source_cfg["extra_key"] = True

    assert window.windowTitle() == "Photogrammetry Dataset Analyser"
    assert window.size().width() == 1240
    assert window.size().height() == 860
    assert window.styleSheet() == APP_STYLESHEET
    assert "extra_key" not in window.session.config
    assert window.session.exiftool_client is fake_exiftool_client
    assert window.session.report is None
    assert window.session.store is None
    assert window.session.photos_by_path == {}
    assert window.session.analysis_stale is False
    assert window.session.duplicates == EMPTY_DUPLICATE_PLAN
    assert window.coordinator.active_task is WorkerTask.IDLE
    assert detect_calls == [True]

    assert window.status_summary_label.text() == ""
    assert window.status_message_label.text() == "Prêt."
    assert window.status_message_label.toolTip() == "Prêt."


def test_set_status_message_empty_multiline_and_explicit_tooltip(
    make_main_window,
    fake_exiftool_client,
) -> None:
    window = make_main_window(exiftool_client=fake_exiftool_client)

    window._set_status_message("Première ligne\nDeuxième ligne\nTroisième")
    assert window.status_message_label.text() == "Première ligne"
    assert window.status_message_label.toolTip() == "Première ligne\nDeuxième ligne\nTroisième"

    window._set_status_message("Résumé court", tooltip="Info détaillée")
    assert window.status_message_label.text() == "Résumé court"
    assert window.status_message_label.toolTip() == "Info détaillée"

    window._set_status_message("")
    assert window.status_message_label.text() == ""
    assert window.status_message_label.toolTip() == ""


def test_status_message_is_plain_text_and_tooltip_is_escaped(
    make_main_window,
    fake_exiftool_client,
) -> None:
    window = make_main_window(exiftool_client=fake_exiftool_client)

    assert window.status_message_label.textFormat() == Qt.PlainText
    window._set_status_message("<b>Prêt</b> & suite", tooltip="<i>Détail</i> & info")

    assert window.status_message_label.text() == "<b>Prêt</b> & suite"
    assert (
        window.status_message_label.toolTip()
        == "&lt;i&gt;Détail&lt;/i&gt; &amp; info"
    )


# ---------------------------------------------------------------------------
# 2. En-tête cliquable du dataset
# ---------------------------------------------------------------------------


def test_header_dataset_label_name_elision_click_open_and_clear(
    make_main_window,
    fake_exiftool_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = make_main_window(exiftool_client=fake_exiftool_client)

    assert window._header_dataset_name(tmp_path / "mon_chantier") == "mon_chantier"

    def _failing_resolve(self: Path) -> Path:
        raise OSError("inaccessible")

    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", _failing_resolve)
        assert window._header_dataset_name(Path(".")) == "."

    opened_urls: list[QUrl] = []

    def fake_open_url(url: QUrl) -> bool:
        opened_urls.append(url)
        return True

    monkeypatch.setattr(QDesktopServices, "openUrl", fake_open_url)

    # Sans chemin actif, le clic reste sans effet.
    window.header_dataset_label.clicked.emit()
    assert opened_urls == []

    long_name = "chantier_" + ("x" * 400)
    dataset = tmp_path / long_name
    window._show_header_dataset(dataset)

    assert window._header_dataset_path == dataset
    assert not window.header_dataset_label.isHidden()
    assert window.header_dataset_label.text().startswith("- ")
    assert len(window.header_dataset_label.text()) < len(f"- {long_name}")
    assert window.header_dataset_label.toolTip() == f"Nom du dossier sur le disque {dataset}"

    window.header_dataset_label.clicked.emit()
    assert opened_urls == [QUrl.fromLocalFile(str(dataset))]

    # Si l'ouverture système échoue, la barre d'état l'indique.
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda _url: False)
    window.header_dataset_label.clicked.emit()
    assert window.status_message_label.text() == f"Impossible d'ouvrir le dossier : {dataset}"

    window._clear_header_dataset()
    assert window._header_dataset_path is None
    assert window.header_dataset_label.text() == ""
    assert window.header_dataset_label.toolTip() == ""
    assert window.header_dataset_label.isHidden()


# ---------------------------------------------------------------------------
# 3. Signaux non couverts du coordinateur et des panneaux
# ---------------------------------------------------------------------------


def test_coordinator_idle_start_failed_and_cancel_requested_wiring(
    make_main_window,
    fake_exiftool_client,
    modal_dialogs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = make_main_window(exiftool_client=fake_exiftool_client)

    window.progress_panel.cancel_button.setEnabled(False)
    window.coordinator.busy_changed.emit(WorkerTask.IDLE)
    assert not window.progress_panel.cancel_button.isEnabled()

    window.coordinator.start_failed.emit("Thread bloqué")
    assert ("QMessageBox.critical", "Erreur interne", "Thread bloqué") in modal_dialogs.recorded

    cancel_calls: list[bool] = []
    monkeypatch.setattr(window.coordinator, "cancel", lambda: cancel_calls.append(True))
    window.progress_panel.cancel_requested.emit()
    assert cancel_calls == [True]


def test_preparation_panel_progress_and_metashape_progress_wiring(
    make_main_window,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, Any]] = []
    progress_panel_calls: list[str] = []

    # La préparation utilise sa progression locale 32 px : ProgressPanel est
    # réservé à l'analyse intégrée à l'espace Analyse et vue globale.
    monkeypatch.setattr(
        ProgressPanel,
        "begin",
        lambda _self, stage="": progress_panel_calls.append("begin"),
    )
    monkeypatch.setattr(
        ProgressPanel,
        "set_progress",
        lambda _self, done, total, label=None: progress_panel_calls.append("set_progress"),
    )
    monkeypatch.setattr(
        ProgressPanel,
        "hide",
        lambda _self: progress_panel_calls.append("hide"),
    )
    monkeypatch.setattr(
        ResultsPanel,
        "set_decision_controls_enabled",
        lambda _self, enabled: events.append(("decision_controls", enabled)),
    )
    monkeypatch.setattr(
        ResultsPanel,
        "refresh_status_counts",
        lambda _self: events.append(("refresh_status_counts", None)),
    )
    monkeypatch.setattr(
        ResultsPanel,
        "apply_preparation_summary",
        lambda _self, summary: events.append(("apply_summary", summary)),
    )

    window = make_main_window(exiftool_client=fake_exiftool_client)
    events.clear()  # ignore les appels de construction éventuels
    progress_panel_calls.clear()

    prep = window.preparation_panel
    summary = make_preparation_summary()
    prep.status_message.emit("Préparation en cours", None)
    assert window.status_message_label.text() == "Préparation en cours"

    prep.progress_started.emit("Précontrôle de la préparation…")
    assert prep._local_progress_active is True
    assert not prep.prep_progress_bar.isHidden()
    assert not prep.prep_stage_label.isHidden()
    assert prep.prep_progress_bar.maximum() == 0  # barre indéterminée
    assert prep.prep_stage_label.text() == "Précontrôle de la préparation…"

    prep.progress_started.emit("Préparation en cours…")
    prep.progress_updated.emit(4, 10, "a.jpg")
    assert prep.prep_progress_bar.maximum() == 10
    assert prep.prep_progress_bar.value() == 4
    assert prep.prep_progress_label.text() == "4 / 10"
    assert prep.prep_stage_label.text() == "a.jpg"
    prep.progress_finished.emit()
    assert prep._local_progress_active is False
    assert prep.prep_progress_bar.isHidden()
    assert prep.prep_cancel_button.isHidden()

    prep.decision_controls_requested.emit(False)
    prep.status_counts_refresh_requested.emit()
    prep.preparation_summary_ready.emit(summary)

    # Les signaux de préparation n'alimentent plus ProgressPanel.
    assert progress_panel_calls == []
    assert events == [
        ("decision_controls", False),
        ("refresh_status_counts", None),
        ("apply_summary", summary),
    ]

    # La progression Metashape reste locale au panneau : progress_panel caché
    # n'est plus alimenté, seule la barre d'état reçoit le texte.
    stages: list[str] = []
    orig_set_stage = window.progress_panel.set_stage

    def _spy_set_stage(label: str) -> None:
        stages.append(label)
        orig_set_stage(label)

    monkeypatch.setattr(window.progress_panel, "set_stage", _spy_set_stage)
    window.metashape_panel.progress_text.emit("Import headless en cours…")
    assert stages == []
    assert window.status_message_label.text() == "Import headless en cours…"

    window.metashape_panel._on_metashape_progress("Import headless en cours…")
    assert stages == []
    assert window.metashape_panel.metashape_stage_label.text() == "Import headless en cours…"
    assert window.status_message_label.text() == "Import headless en cours…"


# ---------------------------------------------------------------------------
# 4. Réinitialisation de session et branches manquantes de _start_analysis
# ---------------------------------------------------------------------------


def test_reset_analysis_state_clears_session_and_downstream_panels(
    make_main_window,
    fake_exiftool_client,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = make_main_window(exiftool_client=fake_exiftool_client)
    report = make_report(photos=(make_photo("a.jpg"),), source_path=dataset_dir)
    window._analysis_finished(report)
    window.session.duplicates = make_duplicate_plan([make_duplicate_group_plan()])
    window.session.analysis_stale = True
    window._pending_records.append(make_photo("b.jpg"))
    window.status_summary_label.setText("Conservées : 1")
    window.metashape_panel.show()
    window.exif_panel.show()
    window.preparation_panel.keep_names_checkbox.setChecked(True)

    calls: list[str] = []
    for obj, method_name, tag in (
        (window.metashape_panel, "stop_poll", "stop_poll"),
        (window.results_panel, "reset_duplicate_filters", "reset_dup_filters"),
        (window.results_panel, "reset", "results_reset"),
        (window.preparation_panel, "reset", "prep_reset"),
        (window.report_panel, "reset", "report_reset"),
    ):
        orig = getattr(obj, method_name)

        def _wrap(*args, _orig=orig, _tag=tag, **kwargs):
            calls.append(_tag)
            return _orig(*args, **kwargs)

        monkeypatch.setattr(obj, method_name, _wrap)

    window._reset_analysis_state()

    assert window._header_dataset_path is None
    assert window.header_dataset_label.isHidden()
    assert window.session.analysis_stale is False
    assert window.session.duplicates == EMPTY_DUPLICATE_PLAN
    assert window.session.report is None
    assert window.session.store is None
    assert window.session.photos_by_path == {}
    assert window._pending_records == []
    assert window.preparation_panel.keep_names_checkbox.isChecked() is False
    assert window.status_summary_label.text() == ""
    assert window.metashape_panel.isHidden()
    assert window.exif_panel.isHidden()
    assert calls == [
        "stop_poll",
        "reset_dup_filters",   # via _reset_duplicate_state()
        "results_reset",
        "reset_dup_filters",   # via ResultsPanel.reset()
        "prep_reset",
        "report_reset",
    ]


def test_start_analysis_empty_folder_path_is_ignored(
    make_main_window,
    fake_exiftool_client,
    modal_dialogs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = make_main_window(exiftool_client=fake_exiftool_client)
    scan_calls: list[Path] = []
    monkeypatch.setattr(
        dataset_scanner,
        "scan_dataset",
        lambda path, _cfg: scan_calls.append(path),
    )

    window.source_panel.folder_edit.setText("")
    window._start_analysis()

    assert scan_calls == []
    assert modal_dialogs.recorded == []


def test_start_analysis_scan_oserror_shows_critical(
    make_main_window,
    fake_exiftool_client,
    modal_dialogs,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = make_main_window(exiftool_client=fake_exiftool_client)

    def _raise_oserror(_folder: Path, _cfg: Mapping[str, Any]):
        raise PermissionError(13, "Permission refusée")

    monkeypatch.setattr(dataset_scanner, "scan_dataset", _raise_oserror)

    window._start_analysis(dataset_dir)

    assert len(modal_dialogs.recorded) == 1
    kind, title, text = modal_dialogs.recorded[0]
    assert kind == "QMessageBox.critical"
    assert title == "Analyse"
    assert "Impossible de lire ce dossier : Permission refusée" in text


def test_start_analysis_restart_declined_with_downstream_open_preserves_session(
    make_main_window,
    fake_exiftool_client,
    modal_dialogs,
    dataset_dir: Path,
    make_jpeg,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("img_01.jpg")
    window = make_main_window(exiftool_client=fake_exiftool_client)
    existing_report = make_report(photos=(make_photo("img_01.jpg"),), source_path=dataset_dir)
    window._analysis_finished(existing_report)
    window.show()
    window.report_panel.show()

    confirm_args: list[tuple[Path, bool]] = []

    def _decline_restart(folder: Path, *, downstream_open: bool = False) -> bool:
        confirm_args.append((folder, downstream_open))
        return False

    monkeypatch.setattr(window.source_panel, "confirm_restart_analysis", _decline_restart)

    window._start_analysis(dataset_dir)

    assert confirm_args == [(dataset_dir, True)]
    assert window.session.report is existing_report
    assert window.progress_panel.isHidden()
    assert modal_dialogs.recorded == []


def test_start_analysis_worker_creation_error_shows_critical(
    make_main_window,
    fake_exiftool_client,
    modal_dialogs,
    dataset_dir: Path,
    make_jpeg,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("img_01.jpg")
    window = make_main_window(exiftool_client=fake_exiftool_client)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("initialisation impossible")

    monkeypatch.setattr("gui.main_window.AnalysisWorker", _boom)

    window._start_analysis(dataset_dir)

    assert modal_dialogs.recorded == [
        (
            "QMessageBox.critical",
            "Analyse",
            "Impossible de démarrer l'analyse : initialisation impossible",
        )
    ]


def test_start_analysis_resets_stale_state_and_wires_worker_slots(
    make_main_window,
    fake_exiftool_client,
    modal_dialogs,
    dataset_dir: Path,
    make_jpeg,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("a.jpg")
    make_jpeg("b.jpg")
    window = make_main_window(exiftool_client=fake_exiftool_client)

    old_report = make_report(photos=(make_photo("old.jpg"),), source_path=dataset_dir)
    window._analysis_finished(old_report)
    window.exif_panel.analysis_invalidated.emit()
    window.metashape_panel.show()
    window.exif_panel.show()
    window._pending_records.append(make_photo("stale.jpg"))

    monkeypatch.setattr(window.source_panel, "confirm_restart_analysis", lambda *_a, **_kw: True)
    stopped: list[str] = []
    monkeypatch.setattr(window.source_panel, "stop_scan_timer", lambda: stopped.append("scan"))
    monkeypatch.setattr(window.metashape_panel, "stop_poll", lambda: stopped.append("poll"))

    captured: dict[str, Any] = {}

    def _fake_start(task, worker, finished_slot, *, slots=None):
        captured["task"] = task
        captured["worker"] = worker
        captured["finished_slot"] = finished_slot
        captured["slots"] = slots
        return True

    monkeypatch.setattr(window.coordinator, "start", _fake_start)

    window.source_panel.folder_edit.setText(str(dataset_dir))
    window._start_analysis()

    assert stopped == ["scan", "poll"]
    assert window.progress_panel.analysis_photo_count == 2
    assert window.session.report is None
    assert window.session.analysis_stale is False
    assert window._pending_records == []
    assert window._banner_label.isHidden()
    assert window.metashape_panel.isHidden()
    assert window.exif_panel.isHidden()
    assert not window.progress_panel.isHidden()
    assert not window.source_panel.analyze_button.isEnabled()
    assert not window.source_panel.folder_edit.isEnabled()
    assert not window.source_panel.browse_button.isEnabled()
    assert not window.source_panel.settings_button.isEnabled()

    assert captured["task"] is WorkerTask.ANALYSIS
    assert isinstance(captured["worker"], AnalysisWorker)
    assert captured["finished_slot"] == window._analysis_finished
    assert set(captured["slots"]) == {
        "progress",
        "stage_changed",
        "file_processed",
        "finding_created",
        "cancelled",
    }

    # Accumulation via _on_file_processed et vidage via _flush_pending_records.
    flushed: list[list[Any]] = []
    monkeypatch.setattr(
        window.results_panel.model,
        "append_records",
        lambda recs: flushed.append(list(recs)),
    )
    window._flush_pending_records()
    assert flushed == []

    sample = make_photo("a.jpg")
    captured["slots"]["file_processed"](sample)
    assert window._pending_records == [sample]
    window._flush_pending_records()
    assert flushed == [[sample]]
    assert window._pending_records == []
    assert modal_dialogs.recorded == []


# ---------------------------------------------------------------------------
# 5. Annulation non fatale, fermeture en cours, doublons refusés et E2E
# ---------------------------------------------------------------------------


def test_analysis_cancelled_without_fatal_error_and_during_closing(
    make_main_window,
    fake_exiftool_client,
    modal_dialogs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = make_main_window(exiftool_client=fake_exiftool_client)
    finished_tasks: list[WorkerTask] = []
    monkeypatch.setattr(
        window.coordinator,
        "finish",
        lambda task: finished_tasks.append(task),
    )
    candidate_updates: list[bool] = []
    monkeypatch.setattr(
        window.source_panel,
        "update_candidate_count",
        lambda: candidate_updates.append(True),
    )

    # 1. Annulation utilisateur sans erreur fatale : aucune modale d'erreur.
    window._pending_records.append(make_photo("a.jpg"))
    window.progress_panel.show()
    window._analysis_cancelled()
    assert finished_tasks == [WorkerTask.ANALYSIS]
    assert window._pending_records == []
    assert window.progress_panel.isHidden()
    assert candidate_updates == [True]
    assert modal_dialogs.recorded == []

    # 2. Pendant la fermeture : ignore même si fatal_error est renseigné.
    candidate_updates.clear()
    window.coordinator._on_worker_error("L'analyse a échoué : tardif")
    assert window.coordinator.fatal_error == "L'analyse a échoué : tardif"
    window.coordinator.begin_closing()
    window._analysis_cancelled()
    assert candidate_updates == []
    assert modal_dialogs.recorded == []


def test_analysis_finished_ignored_while_closing(
    make_main_window,
    fake_exiftool_client,
    modal_dialogs,
    dataset_dir: Path,
) -> None:
    window = make_main_window(exiftool_client=fake_exiftool_client)
    window.coordinator.begin_closing()
    report = make_report(photos=(make_photo("a.jpg"),), source_path=dataset_dir)

    window._analysis_finished(report)

    assert window.session.report is None
    assert window.header_dataset_label.isHidden()
    assert window.preparation_panel.isHidden()
    assert modal_dialogs.recorded == []


def test_analysis_finished_complete_report_without_duplicates_and_button_refresh(
    make_main_window,
    fake_exiftool_client,
    modal_dialogs,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = make_main_window(exiftool_client=fake_exiftool_client)
    p1 = make_photo("a.jpg")
    p2 = make_photo("b.jpg")
    finding = make_finding("iso_high", Severity.ATTENTION, ("a.jpg",))
    report = make_report(
        photos=(p1, p2),
        findings=(finding,),
        source_path=dataset_dir,
        default_dataset_name="mission_complete",
    )

    refreshed: list[str] = []
    orig_enable = window.source_panel.set_analyze_enabled
    orig_refresh = window.source_panel.refresh_analyze_button
    def set_analyze_enabled(value: bool) -> None:
        refreshed.append(f"enable:{value}")
        orig_enable(value)

    def refresh_analyze_button() -> None:
        refreshed.append("refresh")
        orig_refresh()

    monkeypatch.setattr(window.source_panel, "set_analyze_enabled", set_analyze_enabled)
    monkeypatch.setattr(window.source_panel, "refresh_analyze_button", refresh_analyze_button)

    window._analysis_finished(report)

    assert window.session.photos_by_path == {"a.jpg": p1, "b.jpg": p2}
    assert window.session.duplicates == EMPTY_DUPLICATE_PLAN
    # Lot 3 : les sorties en lecture seule sont accessibles dès la fin d'analyse.
    assert not window.report_panel.isHidden()
    assert refreshed == ["enable:True", "refresh"]
    assert (
        window.status_message_label.text()
        == "Analyse terminée : 2 photographies, 1 signalement(s)."
    )
    assert modal_dialogs.recorded == []


def test_analysis_finished_duplicate_resolution_declined(
    make_main_window,
    fake_exiftool_client,
    modal_dialogs,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = make_main_window(exiftool_client=fake_exiftool_client)
    p1 = make_photo("orig.jpg")
    p2 = make_photo("orig - copie.jpg")
    report = make_report(photos=(p1, p2), source_path=dataset_dir)
    plan = make_duplicate_plan(
        [make_duplicate_group_plan(keeper="orig.jpg", copies=("orig - copie.jpg",))]
    )

    monkeypatch.setattr("gui.main_window.plan_duplicate_resolution", lambda _r: plan)
    monkeypatch.setattr("gui.main_window.confirm_duplicate_plan", lambda _w, _p: False)

    finished_visible: list[tuple[Any, ...]] = []
    original_finish_report = window.results_panel.finish_report

    def _spy_finish_report(rep, visible_photos):
        finished_visible.append(visible_photos)
        return original_finish_report(rep, visible_photos)

    monkeypatch.setattr(window.results_panel, "finish_report", _spy_finish_report)

    window._analysis_finished(report)

    assert window.session.duplicates == EMPTY_DUPLICATE_PLAN
    assert window.session.store is not None
    assert window.session.store.status_of("orig.jpg") == PhotoStatus.TO_REVIEW
    assert window.session.store.status_of("orig - copie.jpg") == PhotoStatus.TO_REVIEW
    # DatasetReport trie photos par relative_path : « orig - copie.jpg » passe avant.
    assert finished_visible == [report.photos]
    assert tuple(photo.relative_path for photo in finished_visible[0]) == (
        "orig - copie.jpg",
        "orig.jpg",
    )
    assert "doublon(s) résolu(s)" not in window.status_message_label.text()
    assert modal_dialogs.recorded == []


def test_analysis_end_to_end_via_source_button_and_real_worker(
    make_main_window,
    default_cfg,
    fake_exiftool_client,
    modal_dialogs,
    dataset_dir: Path,
    make_jpeg,
    qt_app,
) -> None:
    cfg = copy.deepcopy(default_cfg)
    cfg["analysis"]["detect_exact_duplicates"] = True

    orig = make_jpeg("orig.jpg")
    (dataset_dir / "orig - copie.jpg").write_bytes(orig.read_bytes())

    window = make_main_window(cfg, exiftool_client=fake_exiftool_client)
    modal_dialogs.question_result = QMessageBox.Yes
    modal_dialogs.exec_result = QMessageBox.Yes

    window.source_panel.folder_edit.setText(str(dataset_dir))
    window.source_panel.update_candidate_count()
    assert window.source_panel.analyze_button.isEnabled()

    loop = QEventLoop()
    timed_out = False

    def _on_busy(task: WorkerTask) -> None:
        if task is WorkerTask.IDLE:
            loop.quit()

    def _on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        loop.quit()

    window.coordinator.busy_changed.connect(_on_busy)
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(_on_timeout)
    timer.start(10000)

    window.source_panel.analyze_button.click()
    if window.coordinator.active_task is not WorkerTask.IDLE:
        loop.exec()
    timer.stop()
    qt_app.processEvents()

    assert not timed_out
    assert window.coordinator.active_task is WorkerTask.IDLE
    assert window.session.report is not None
    assert not window.session.report.is_partial
    assert window.session.duplicates.resolved
    assert window.session.duplicates.keepers == frozenset({"orig.jpg"})
    assert window.session.duplicates.rejected == frozenset({"orig - copie.jpg"})
    assert not window.results_panel.isHidden()
    assert not window.preparation_panel.isHidden()
    assert len(modal_dialogs.recorded) == 1

    # active_task repasse à IDLE avant la fin effective du QThread : attendre
    # cette dernière et drainer les objets avant de passer aux tests suivants.
    assert window.coordinator.cleanup() is True
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qt_app.processEvents()


# ---------------------------------------------------------------------------
# 6. Paramètres : annulation via signal et rafraîchissements à la validation
# ---------------------------------------------------------------------------


def test_open_settings_rejected_via_signal_does_not_save_or_reload(
    make_main_window,
    fake_exiftool_client,
    isolated_settings_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window: Any = make_main_window(exiftool_client=fake_exiftool_client)
    session: Any = window.session
    fake_dialog = _FakeSettingsDialog(QDialog.Rejected)
    monkeypatch.setattr("gui.main_window.SettingsDialog", fake_dialog.factory)

    detect_calls: list[bool] = []
    monkeypatch.setattr(window.metashape_panel, "detect", lambda: detect_calls.append(True))

    window.source_panel.settings_requested.emit()

    assert len(fake_dialog.received) == 1
    assert fake_dialog.received[0][1] is window
    assert not isolated_settings_path.exists()
    assert session.exiftool_client is fake_exiftool_client
    assert detect_calls == []


def test_open_settings_accepted_triggers_panel_refreshes(
    make_main_window,
    default_cfg,
    fake_exiftool_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = make_main_window(default_cfg, exiftool_client=fake_exiftool_client)
    fake_dialog = _FakeSettingsDialog(QDialog.Accepted, default_cfg)
    monkeypatch.setattr("gui.main_window.SettingsDialog", fake_dialog.factory)

    events: list[str] = []
    monkeypatch.setattr(
        window.source_panel, "update_candidate_count", lambda: events.append("candidates")
    )
    monkeypatch.setattr(window.metashape_panel, "detect", lambda: events.append("detect"))
    monkeypatch.setattr(
        window.metashape_panel, "refresh_buttons", lambda: events.append("refresh_ms")
    )
    monkeypatch.setattr(
        window.results_panel, "refresh_status_counts", lambda: events.append("status_counts")
    )

    window._open_settings()

    assert events == ["candidates", "detect", "refresh_ms", "status_counts"]