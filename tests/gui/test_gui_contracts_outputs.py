"""Contrats des sorties : exports de rapports, Metashape et module EXIF.

Invariants protégés :
- export HTML/JSON/CSV : confirmation préalable, refus = aucune écriture,
  détails par défaut et ouverture du dossier de sortie ;
- import Metashape partiel (avertissement structuré, polling du projet ouvert) ;
- module EXIF : confirmations, refus sans lancement, export GPS en lecture
  seule, cache de la pastille d'export et invalidation de l'analyse après
  suppression effective.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QMessageBox

from core.exceptions import MetashapeNotFoundError
from gui.exif_panel import ExifPanel
from gui.worker_runner import WorkerTask
from gui.workflow_state import PREPARATION_PREPARED, build_workflow_ui_state
from services import exif_editor, metashape_launcher, report_generator
from tests.conftest import FakeExifToolClient, ModalDialogController
from tests.factories import (
    make_exif_edit_summary,
    make_export_result,
    make_metashape_result,
    make_photo,
    make_report,
)
from tests.gui.main_window_helpers import _install_complete_report


def test_report_export_contracts(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)

    # Bloqué silencieusement si un worker tourne
    monkeypatch.setattr(win.coordinator, "is_thread_running", lambda: True)
    export_calls: list[Any] = []
    monkeypatch.setattr(
        report_generator, "export_bundle", lambda *a, **kw: export_calls.append(a)
    )
    recorded_before = len(modal_dialogs.recorded)
    win.report_panel._export_report()
    assert export_calls == []
    assert len(modal_dialogs.recorded) == recorded_before

    monkeypatch.setattr(win.coordinator, "is_thread_running", lambda: False)

    # Chemin pointant sur un fichier existant → refusé avant toute confirmation
    bad_target = dataset_dir / "not_a_dir.txt"
    bad_target.write_text("x", encoding="utf-8")
    win.report_panel.output_dir_edit.setText(str(bad_target))
    recorded_before = len(modal_dialogs.recorded)
    win.report_panel._export_report()
    assert modal_dialogs.recorded[-1][:2] == ("QMessageBox.warning", "Export impossible")
    assert [
        entry
        for entry in modal_dialogs.recorded[recorded_before:]
        if entry[0] == "QMessageBox.question"
    ] == []

    # Export valide (confirmé par « Oui »)
    modal_dialogs.question_result = QMessageBox.Yes
    out_dir = dataset_dir / "_prep" / "reports"
    win.report_panel.output_dir_edit.setText(str(out_dir))
    win.report_panel.inventory_checkbox.setChecked(False)
    win.report_panel.json_checkbox.setChecked(False)
    captured: list[dict[str, Any]] = []

    def _fake_export(
        rep,
        statuses,
        target,
        cfg,
        include_inventory=True,
        *,
        include_json=True,
        preparation_applied=False,
    ):
        captured.append(
            {
                "statuses": dict(statuses),
                "target": Path(target),
                "inv": include_inventory,
                "json": include_json,
                "preparation_applied": preparation_applied,
            }
        )
        return make_export_result(
            html_file=Path(target) / "report_dataset_2026-01-01.html",
            json_file=(
                Path(target) / "report_dataset_2026-01-01.json"
                if include_json
                else None
            ),
            inventory_file=(
                Path(target) / "inventaire_dataset_2026-01-01.csv"
                if include_inventory
                else None
            ),
            total_rows=1,
            truncated_rows=1,
        )

    monkeypatch.setattr(report_generator, "export_bundle", _fake_export)
    recorded_before = len(modal_dialogs.recorded)
    win.report_panel._export_report()

    assert captured[0]["inv"] is False
    assert captured[0]["json"] is False
    assert captured[0]["target"] == out_dir
    assert captured[0]["preparation_applied"] is False
    assert modal_dialogs.recorded[recorded_before:][0][:2] == (
        "QMessageBox.question",
        "Exporter le rapport",
    )
    assert modal_dialogs.recorded[-1][:2] == ("QMessageBox.exec", "Rapport exporté")
    assert "Rapport exporté" in win.status_message_label.text()

    win.report_panel.apply_workflow_state(
        build_workflow_ui_state(
            has_report=True, preparation_status=PREPARATION_PREPARED
        )
    )
    win.report_panel._export_report()
    assert captured[1]["preparation_applied"] is True


def test_report_export_button_tooltip_reflects_preparation_state(
    make_main_window,
    dataset_dir: Path,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    panel = win.report_panel

    assert panel.export_button.toolTip() == (
        "Aucune analyse disponible : lancez d'abord une analyse."
    )

    _install_complete_report(win, report)
    assert panel.export_button.isEnabled()
    assert panel.export_button.toolTip() == (
        "Exporter un rapport HTML autonome, détaillé et instantané du dataset "
        "(état du tri au moment de l'export, sans déplacement des photographies). "
        "Les coordonnées GPS sont exclues."
    )

    panel.apply_workflow_state(
        build_workflow_ui_state(
            has_report=True, preparation_status=PREPARATION_PREPARED
        )
    )
    assert panel.export_button.isEnabled()
    assert panel.export_button.toolTip() == (
        "Exporter un rapport HTML autonome et détaillé du dataset. "
        "Les coordonnées GPS sont exclues."
    )

    panel.apply_workflow_state(
        build_workflow_ui_state(has_report=True, active_task_name="EXIF")
    )
    assert not panel.export_button.isEnabled()
    assert "cours" in panel.export_button.toolTip()

    panel.apply_workflow_state(build_workflow_ui_state(has_report=True))
    assert panel.export_button.isEnabled()
    assert panel.export_button.toolTip() == (
        "Exporter un rapport HTML autonome, détaillé et instantané du dataset "
        "(état du tri au moment de l'export, sans déplacement des photographies). "
        "Les coordonnées GPS sont exclues."
    )


def test_report_export_confirmation_refusal_creates_nothing(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contrat : refus de confirmation d'export = zéro écriture sur disque."""
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    target = tmp_path / "refus_export"
    win.report_panel.output_dir_edit.setText(str(target))
    calls: list[Any] = []
    monkeypatch.setattr(
        report_generator, "export_bundle", lambda *a, **kw: calls.append(a)
    )

    for answer in (QMessageBox.No, QMessageBox.Cancel):
        modal_dialogs.recorded.clear()
        modal_dialogs.question_result = answer
        win.report_panel._export_report()
        assert calls == []
        assert not target.exists()
        assert [(kind, title) for kind, title, _ in modal_dialogs.recorded] == [
            ("QMessageBox.question", "Exporter le rapport")
        ]


def test_report_export_confirmation_details_and_default_button(
    make_main_window,
    dataset_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contrat : la confirmation d'export détaille les fichiers et exclut les coordonnées GPS."""
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    target = tmp_path / "confirm_export"
    win.report_panel.output_dir_edit.setText(str(target))
    captured: list[dict[str, Any]] = []

    def fake_question(
        _parent: Any,
        title: str = "",
        text: str = "",
        buttons: Any = None,
        default: Any = None,
    ) -> Any:
        captured.append(
            {"title": title, "text": text, "buttons": buttons, "default": default}
        )
        return QMessageBox.No

    monkeypatch.setattr(QMessageBox, "question", fake_question)
    calls: list[Any] = []
    monkeypatch.setattr(
        report_generator, "export_bundle", lambda *a, **kw: calls.append(a)
    )

    win.report_panel.inventory_checkbox.setChecked(True)
    win.report_panel.json_checkbox.setChecked(True)
    win.report_panel._export_report()
    first = captured[-1]
    assert first["title"] == "Exporter le rapport"
    assert first["buttons"] == (QMessageBox.Yes | QMessageBox.No)
    assert first["default"] == QMessageBox.Yes
    assert str(target) in first["text"]
    assert "AAAA-MM-JJ_HHhMMmSSs" in first["text"]
    assert "report_<dataset>_<horodatage>.html" in first["text"]
    assert "report_<dataset>_<horodatage>.json" in first["text"]
    assert "inventaire_<dataset>_<horodatage>.csv" in first["text"]
    assert "coordonnées GPS sont exclues" in first["text"]
    assert "ne sont pas supprimés" in first["text"]
    assert (
        "Fichiers qui seront créés (horodatés à la seconde, format "
        "AAAA-MM-JJ_HHhMMmSSs) :\n\n• report_<dataset>_<horodatage>.html"
        in first["text"]
    )

    win.report_panel.inventory_checkbox.setChecked(False)
    win.report_panel.json_checkbox.setChecked(False)
    win.report_panel._export_report()
    second = captured[-1]["text"]
    assert "Export JSON : non inclus (case décochée)" in second
    assert "report_<dataset>_<horodatage>.json" not in second
    assert "Inventaire CSV : non inclus (case décochée)" in second
    assert "inventaire_<dataset>_<horodatage>.csv" not in second

    win.report_panel.json_checkbox.setChecked(True)
    win.report_panel._export_report()
    third = captured[-1]["text"]
    assert "report_<dataset>_<horodatage>.json" in third
    assert "Export JSON : non inclus" not in third
    assert "Inventaire CSV : non inclus (case décochée)" in third
    assert "inventaire_<dataset>_<horodatage>.csv" not in third
    assert calls == []
    assert not target.exists()


def test_report_export_success_dialog_opens_folder(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    modal_dialogs.question_result = QMessageBox.Yes
    out_dir = tmp_path / "dossier_export"
    win.report_panel.output_dir_edit.setText(str(out_dir))
    html_name = "report_dataset_2026-12-25_12h54m44s.html"

    def fake_export(
        rep: Any,
        statuses: Any,
        target: Any,
        cfg: Any,
        include_inventory: bool = True,
        *,
        include_json: bool = True,
        preparation_applied: bool = False,
    ) -> Any:
        return make_export_result(
            html_file=Path(target) / html_name,
            json_file=(
                Path(target) / "report_dataset_2026-12-25_12h54m44s.json"
                if include_json
                else None
            ),
            inventory_file=(
                Path(target) / "inventaire_dataset_2026-12-25_12h54m44s.csv"
            ),
        )

    monkeypatch.setattr(report_generator, "export_bundle", fake_export)
    boxes: list[QMessageBox] = []
    clicked_text = {"value": "Ouvrir le dossier"}

    def fake_exec(box: QMessageBox) -> int:
        boxes.append(box)
        button = next(b for b in box.buttons() if b.text() == clicked_text["value"])
        if clicked_text["value"] == "Ouvrir le dossier":
            default = box.defaultButton()
            assert default is not None and default.text() == "OK"
        button.click()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    opened: list[QUrl] = []
    open_result = {"value": True}

    def fake_open(url: QUrl) -> bool:
        opened.append(url)
        return open_result["value"]

    monkeypatch.setattr(QDesktopServices, "openUrl", fake_open)

    # 1. Bouton « Ouvrir le dossier » : ouvre le dossier parent du HTML
    win.report_panel._export_report()
    assert boxes[0].windowTitle() == "Rapport exporté"
    assert "inventaire_dataset_2026-12-25_12h54m44s.csv" in boxes[0].text()
    assert "Un export JSON" not in boxes[0].text()
    assert len(opened) == 1
    assert Path(opened[0].toLocalFile()) == out_dir.resolve()
    assert "Rapport exporté" in win.status_message_label.text()

    # 2. Bouton « OK » : aucune ouverture de dossier (JSON coché)
    win.report_panel.json_checkbox.setChecked(True)
    clicked_text["value"] = "OK"
    win.report_panel._export_report()
    assert "report_dataset_2026-12-25_12h54m44s.json" in boxes[1].text()
    assert len(opened) == 1
    assert "Rapport exporté" in win.status_message_label.text()

    # 3. Échec d'ouverture : message d'erreur en barre d'état
    clicked_text["value"] = "Ouvrir le dossier"
    open_result["value"] = False
    win.report_panel._export_report()
    assert len(opened) == 2
    assert "Impossible d'ouvrir le dossier d'export : " in (
        win.status_message_label.text()
    )
    assert str(out_dir.resolve()) in win.status_message_label.text()


def test_metashape_detect_handles_not_found_and_logs_unexpected_error(
    make_main_window,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def not_found(_config):
        raise MetashapeNotFoundError("absent")

    monkeypatch.setattr(metashape_launcher, "find_metashape_executable", not_found)
    win = make_main_window(
        exiftool_client=FakeExifToolClient(), detect_metashape=True
    )
    assert win.metashape_panel._executable is None
    assert (
        win.metashape_panel.metashape_status_label.text()
        == "Metashape n'est pas détecté sur cet appareil."
    )

    def broken(_config):
        raise RuntimeError("registre illisible")

    monkeypatch.setattr(metashape_launcher, "find_metashape_executable", broken)
    with caplog.at_level("ERROR", logger="gui.metashape_panel"):
        win.metashape_panel.detect()
    assert win.metashape_panel._executable is None
    status = win.metashape_panel.metashape_status_label.text()
    assert "n'est pas détecté" not in status
    assert "registre illisible" in status
    assert "registre illisible" in caplog.text


def test_metashape_refresh_buttons_logs_find_project_and_poll_errors(
    make_main_window,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    win.metashape_panel._executable = Path("metashape.exe")

    def broken_find_project(*_args, **_kwargs):
        raise RuntimeError("find_project en panne")

    monkeypatch.setattr(metashape_launcher, "find_project", broken_find_project)
    with caplog.at_level("ERROR", logger="gui.metashape_panel"):
        win.metashape_panel.refresh_buttons()
    assert not win.metashape_panel.create_psx_button.isEnabled()
    assert not win.metashape_panel.open_psx_button.isEnabled()
    assert "find_project en panne" in caplog.text
    assert "invalide" not in win.metashape_panel.create_psx_button.toolTip().lower()

    monkeypatch.setattr(
        metashape_launcher,
        "find_project",
        lambda source, name: dataset_dir / f"{name}.psx",
    )
    monkeypatch.setattr(
        metashape_launcher, "has_exploitable_preparation", lambda *_a, **_kw: True
    )

    def broken_is_open(*_args, **_kwargs):
        raise RuntimeError("is_project_open en panne")

    monkeypatch.setattr(metashape_launcher, "is_project_open", broken_is_open)
    with caplog.at_level("ERROR", logger="gui.metashape_panel"):
        win.metashape_panel.refresh_buttons()
    assert not win.metashape_panel.create_psx_button.isEnabled()
    assert not win.metashape_panel.open_psx_button.isEnabled()
    assert "is_project_open en panne" in caplog.text


def test_metashape_create_and_open_handle_dataset_name_error(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    win.metashape_panel._executable = Path("metashape.exe")

    def broken_name(*_args, **_kwargs):
        raise OSError("nom illisible")

    monkeypatch.setattr(metashape_launcher, "load_dataset_name", broken_name)

    # Boutons désactivés par l'échec de refresh_buttons : scénario interne, appels directs volontaires.
    win.metashape_panel._metashape_create()
    kind, title, message = modal_dialogs.recorded[-1]
    assert (kind, title) == ("QMessageBox.warning", "Metashape")
    assert "nom illisible" in message

    win.metashape_panel._metashape_open()
    kind, title, message = modal_dialogs.recorded[-1]
    assert (kind, title) == ("QMessageBox.warning", "Metashape")
    assert "nom illisible" in message


def test_metashape_partial_warning_distinguishes_errors_from_unsupported(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)

    structured = make_metashape_result(
        success=True,
        has_warnings=True,
        imported_count=8,
        requested_count=12,
        ignored_counts_by_ext=((".cr3", 2), (".jpg", 1)),
        errors_by_ext=((".jpg", "mémoire insuffisante"),),
        unsupported_formats=".cr3 : 2, .jpg : 1 (mémoire insuffisante)",
    )
    win.metashape_panel._on_metashape_result(structured)
    win.metashape_panel._metashape_finished(True, structured.message)
    body = modal_dialogs.recorded[-1][2]
    assert "Fichiers non importés : 4" in body
    assert "Fichiers non supportés" not in body
    assert "Formats non supportés : .cr3 : 2" in body
    assert "Erreurs d'import : .jpg : 1 (mémoire insuffisante)" in body

    legacy = make_metashape_result(
        success=True,
        has_warnings=True,
        imported_count=8,
        requested_count=12,
        unsupported_formats=".cr3 : 2, .jpg : erreur (disque plein)",
    )
    formatted = win.metashape_panel._format_metashape_partial_warning(legacy)
    assert "Fichiers non importés : 4" in formatted
    assert "Formats non supportés : .cr3 : 2" in formatted
    assert "Erreurs d'import : .jpg : erreur (disque plein)" in formatted


def test_metashape_refresh_buttons_handles_corrupt_mapping(
    make_main_window,
    dataset_dir: Path,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    win.metashape_panel._executable = Path("metashape.exe")
    prep = dataset_dir / "_prep"
    prep.mkdir()
    (prep / "rename_mapping.csv").write_text("a,b\n1,2\n", encoding="utf-8")

    win.metashape_panel.refresh_buttons()

    assert not win.metashape_panel.create_psx_button.isEnabled()
    assert not win.metashape_panel.open_psx_button.isEnabled()
    assert "illisible" in win.metashape_panel.create_psx_button.toolTip().lower()


def test_metashape_refresh_buttons_handles_invalid_dataset_name(
    make_main_window,
    dataset_dir: Path,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    win.metashape_panel._executable = Path("metashape.exe")
    win.metashape_panel.set_dataset_name_provider(lambda: "-mon-site")

    win.metashape_panel.refresh_buttons()

    assert not win.metashape_panel.create_psx_button.isEnabled()
    assert not win.metashape_panel.open_psx_button.isEnabled()
    assert "invalide" in win.metashape_panel.create_psx_button.toolTip().lower()
    assert "invalide" in win.metashape_panel.open_psx_button.toolTip().lower()


def test_metashape_partial_import_warning_and_polling(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    win.metashape_panel._executable = Path("metashape.exe")

    log_path = dataset_dir / "_prep" / "metashape_import.log"
    partial_result = make_metashape_result(
        success=True,
        has_warnings=True,
        imported_count=8,
        requested_count=10,
        ignored_files=("raw_1.cr3", "raw_2.cr3"),
        unsupported_formats=".cr3 : 2",
        psx_path=dataset_dir / "dataset.psx",
        message=(
            "Projet créé avec avertissement : 8/10 photographies importées\n"
            f"Détails consignés dans : {log_path}"
        ),
    )

    monkeypatch.setattr(
        metashape_launcher, "has_exploitable_preparation", lambda *_a, **_kw: True
    )
    monkeypatch.setattr(metashape_launcher, "is_project_open", lambda *_a, **_kw: False)

    win.coordinator._active_task = WorkerTask.METASHAPE
    win.metashape_panel._on_metashape_result(partial_result)
    win.metashape_panel._metashape_finished(True, partial_result.message)

    kind, title, body = modal_dialogs.recorded[-1]
    assert (kind, title) == ("QMessageBox.warning", "Metashape — Import partiel")
    assert "Fichiers ouverts : 8 / 10" in body
    assert "Fichiers non importés : 2" in body
    assert "Formats non supportés : .cr3 : 2" in body
    assert "Erreurs d'import" not in body
    assert f"Détails consignés dans : {log_path}" in body
    assert win.status_message_label.text() == partial_result.message.splitlines()[0]
    assert win.status_message_label.toolTip() == partial_result.message

    # Polling : projet ouvert → open_psx_button désactivé puis réactivé à la fermeture.
    psx = dataset_dir / "dataset.psx"
    psx.write_text("psx", encoding="utf-8")
    open_state = {"open": True}
    monkeypatch.setattr(
        metashape_launcher, "is_project_open", lambda *_a, **_kw: open_state["open"]
    )
    win.metashape_panel.refresh_buttons()
    assert not win.metashape_panel.open_psx_button.isEnabled()
    assert win.metashape_panel._open_timer.isActive()

    open_state["open"] = False
    win.metashape_panel._poll_metashape_project()
    assert win.metashape_panel.open_psx_button.isEnabled()
    assert not win.metashape_panel._open_timer.isActive()


def test_exif_strip_gps_without_export_branches(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)

    started_ops: list[str] = []

    def start_worker(worker, **_kwargs) -> bool:
        started_ops.append(worker._operation)
        return True

    panel = ExifPanel(
        win.session,
        win.coordinator,
        win,
        start_worker=start_worker,
    )
    monkeypatch.setattr(exif_editor, "has_existing_gps_export", lambda *_a, **_kw: None)

    # Choix « Oui » (exporter avant) : lance export_gps uniquement.
    modal_dialogs.question_result = QMessageBox.Yes
    panel._exif_strip_gps()
    assert started_ops == ["export_gps"]

    # Choix « Annuler » : aucune opération.
    started_ops.clear()
    modal_dialogs.question_result = QMessageBox.Cancel
    panel._exif_strip_gps()
    assert started_ops == []

    # Choix « Non » puis confirmation « Oui » : lance strip_gps.
    answers = iter([QMessageBox.No, QMessageBox.Yes])
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_a, **_kw: next(answers)
    )
    panel._exif_strip_gps()
    assert started_ops == ["strip_gps"]


def test_exif_strip_all_confirmation_and_invalidation(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contrat : la suppression EXIF effective invalide l'analyse et bloque la préparation."""
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    win.show()
    win.source_panel.folder_edit.setText(str(dataset_dir))
    win.source_panel.stop_scan_timer()
    _install_complete_report(win, report)

    started: list[str] = []

    def fake_start(_task, worker, *_args, **_kwargs) -> bool:
        started.append(worker._operation)
        return True

    monkeypatch.setattr(win.coordinator, "start", fake_start)

    # Saisie incorrecte → refusée sans lancer de worker.
    modal_dialogs.input_text_result = ("supprimer", True)
    win.exif_panel._exif_strip_all()
    assert started == []
    assert modal_dialogs.recorded[-1][:2] == ("QMessageBox.warning", "Confirmation refusée")

    # Saisie exacte (espaces tolérés) → lance strip_all.
    modal_dialogs.input_text_result = ("  SUPPRIMER  ", True)
    win.exif_panel._exif_strip_all()
    assert started == ["strip_all"]

    # export_gps n'invalide pas l'analyse ; strip_all avec 0 traité/0 échec non plus.
    win.exif_panel._exif_finished(
        make_exif_edit_summary(
            operation="export_gps",
            processed_count=2,
            export_file=dataset_dir / "gps.csv",
        )
    )
    assert not win.session.analysis_stale
    win.exif_panel._exif_finished(
        make_exif_edit_summary(operation="strip_all", processed_count=0, failed_count=0)
    )
    assert not win.session.analysis_stale

    # strip_gps ayant traité un fichier → invalide l'analyse et bloque la préparation.
    win.exif_panel._exif_finished(make_exif_edit_summary(operation="strip_gps", processed_count=1))
    assert win.session.analysis_stale
    assert win._banner_label.isVisible()
    assert "obsolète" in win._banner_label.text()
    assert not win.preparation_panel.prepare_button.isEnabled()
    assert win.source_panel.analyze_button.text() == "Relancer l'analyse"
    assert bool(win.source_panel.analyze_button.property("accent"))


def test_exif_global_failure_is_critical_without_analysis_invalidation(
    make_main_window, modal_dialogs: ModalDialogController, dataset_dir: Path
) -> None:
    """Contrat : un échec global EXIF est signalé sans invalider l'analyse."""
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    summary = make_exif_edit_summary(
        operation="strip_gps",
        global_error="Lecture préalable impossible : timeout",
        unprocessed_files=("a.jpg", "b.jpg"),
    )

    win.exif_panel._exif_finished(summary)

    assert modal_dialogs.recorded[-1][0] == "QMessageBox.critical"
    assert "Lecture préalable impossible" in modal_dialogs.recorded[-1][2]
    assert "a.jpg, b.jpg" in modal_dialogs.recorded[-1][2]
    assert "en échec" in win.status_message_label.text()
    assert not win.session.analysis_stale


def test_exif_export_finish_displays_file_and_rejects_missing_export(
    make_main_window, modal_dialogs: ModalDialogController, dataset_dir: Path
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    export_file = dataset_dir / "gps.csv"

    win.exif_panel._exif_finished(
        make_exif_edit_summary(
            operation="export_gps", processed_count=1, export_file=export_file
        )
    )
    assert modal_dialogs.recorded[-1][:2] == (
        "QMessageBox.exec",
        "Export des GPS : terminée",
    )
    assert str(export_file) in modal_dialogs.recorded[-1][2]

    win.exif_panel._exif_finished(
        make_exif_edit_summary(operation="export_gps", export_file=None)
    )
    assert modal_dialogs.recorded[-1][0] == "QMessageBox.critical"
    assert "aucun fichier" in modal_dialogs.recorded[-1][2].lower()
    assert "en échec" in win.status_message_label.text()


def test_exif_export_gps_confirmation_refusal_starts_nothing(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contrat : refus de confirmation d'export GPS = aucun worker lancé, aucun fichier créé."""
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    started: list[str] = []

    def fake_start(_task, worker, *_a, **_kw) -> bool:
        started.append(worker._operation)
        return True

    monkeypatch.setattr(win.coordinator, "start", fake_start)
    reports_dir = dataset_dir / "_prep" / "reports"

    for answer in (QMessageBox.No, QMessageBox.Cancel):
        modal_dialogs.recorded.clear()
        modal_dialogs.question_result = answer
        win.exif_panel.exif_export_button.click()
        assert started == []
        assert not reports_dir.exists()
        assert [(kind, title) for kind, title, _ in modal_dialogs.recorded] == [
            ("QMessageBox.question", "Exporter les GPS")
        ]


def test_exif_export_gps_confirmation_details_and_default_button(
    make_main_window,
    default_cfg: dict[str, Any],
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contrat : l'export GPS est en lecture seule et n'annonce que le CSV horodaté et son journal."""
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    captured: list[dict[str, Any]] = []

    def fake_question(
        _parent: Any,
        title: str = "",
        text: str = "",
        buttons: Any = None,
        default: Any = None,
    ) -> Any:
        captured.append(
            {"title": title, "text": text, "buttons": buttons, "default": default}
        )
        return QMessageBox.No

    monkeypatch.setattr(QMessageBox, "question", fake_question)
    win.exif_panel.exif_export_button.click()
    first = captured[-1]
    assert first["title"] == "Exporter les GPS"
    assert first["buttons"] == (QMessageBox.Yes | QMessageBox.No)
    assert first["default"] == QMessageBox.Yes
    text = first["text"]
    assert text == (
        "Confirmer l'export des coordonnées GPS de toutes les photographies à la racine?\n"
        "\n"
        f'Dossier de destination: "{dataset_dir / "_prep" / "reports"}"\n'
        "\n"
        "Fichiers concernés (horodatés à la seconde, format AAAA-MM-JJ_HHhMMmSSs) :\n"
        "\n"
        "• Nouveau fichier CSV : geolocalisation_<dataset>_<horodatage>.csv\n"
        "• Journal de traçabilité (créé si absent, puis complété en ajout seul) : "
        f"{dataset_dir / '_prep' / 'exif_edit_mapping.csv'}\n"
        "\n"
        "Les photographies ne sont pas modifiées. Les exports précédents ne sont pas supprimés.\n"
        "\n"
        "Voulez-vous continuer ?"
    )
    assert "exif_edit_mapping_v2.csv" not in text

    custom_cfg = copy.deepcopy(default_cfg)
    custom_cfg["preparation"]["prep_dir"] = "_prep_perso"
    custom_win = make_main_window(
        custom_cfg, exiftool_client=FakeExifToolClient()
    )
    _install_complete_report(custom_win, report)
    custom_win.exif_panel.exif_export_button.click()
    custom_text = captured[-1]["text"]
    assert str(dataset_dir / "_prep_perso" / "reports") in custom_text
    assert str(dataset_dir / "_prep_perso" / "exif_edit_mapping.csv") in custom_text


def test_exif_export_gps_success_dialog_opens_folder(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    export_file = dataset_dir / "_prep" / "reports" / "gps_2026.csv"
    boxes: list[QMessageBox] = []
    clicked_text = {"value": "Ouvrir le dossier"}

    def fake_exec(box: QMessageBox) -> int:
        boxes.append(box)
        button = next(b for b in box.buttons() if b.text() == clicked_text["value"])
        if clicked_text["value"] == "Ouvrir le dossier":
            default = box.defaultButton()
            assert default is not None and default.text() == "OK"
        button.click()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    opened: list[QUrl] = []
    open_result = {"value": True}

    def fake_open(url: QUrl) -> bool:
        opened.append(url)
        return open_result["value"]

    monkeypatch.setattr(QDesktopServices, "openUrl", fake_open)
    success = make_exif_edit_summary(
        operation="export_gps", processed_count=1, export_file=export_file
    )

    # 1. Bouton « Ouvrir le dossier » : ouvre le dossier parent du CSV
    win.exif_panel._exif_finished(success)
    assert boxes[0].windowTitle() == "Export des GPS : terminée"
    assert str(export_file) in boxes[0].text()
    assert len(opened) == 1
    assert Path(opened[0].toLocalFile()) == export_file.resolve().parent

    # 2. Bouton « OK » : aucune ouverture
    clicked_text["value"] = "OK"
    win.exif_panel._exif_finished(success)
    assert len(opened) == 1

    # 3. Échec d'ouverture : message d'erreur en barre d'état
    clicked_text["value"] = "Ouvrir le dossier"
    open_result["value"] = False
    win.exif_panel._exif_finished(success)
    assert len(opened) == 2
    assert "Impossible d'ouvrir le dossier d'export : " in (
        win.status_message_label.text()
    )
    assert str(export_file.resolve().parent) in win.status_message_label.text()


def test_exif_export_gps_warning_keeps_standard_dialog(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    export_file = dataset_dir / "_prep" / "reports" / "gps_2026.csv"

    win.exif_panel._exif_finished(
        make_exif_edit_summary(
            operation="export_gps",
            processed_count=1,
            failed_count=1,
            export_file=export_file,
        )
    )
    assert modal_dialogs.recorded[-1][0] == "QMessageBox.warning"


def test_exif_cancelled_fatal_error_invalidates_strip_operation(
    make_main_window, modal_dialogs: ModalDialogController, dataset_dir: Path
) -> None:
    """Contrat : une opération EXIF fatale invalide l'analyse (les fichiers ont pu changer)."""
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)

    win.coordinator._active_task = WorkerTask.EXIF
    win.coordinator._exif_operation = "strip_gps"
    win.coordinator._on_worker_error("L'opération EXIF a échoué : crash ExifTool")

    win.exif_panel._exif_cancelled()

    assert win.coordinator.active_task is WorkerTask.IDLE
    assert win.session.analysis_stale
    assert modal_dialogs.recorded[-1][:2] == ("QMessageBox.critical", "Opération EXIF en échec")


def test_metashape_absent_label_explains_required_preparation(
    make_main_window,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    panel = win.metashape_panel
    panel._executable = Path("metashape.exe")
    monkeypatch.setattr(
        metashape_launcher, "is_project_open", lambda *_a, **_kw: False
    )

    panel.refresh_buttons()

    assert panel.metashape_project_label.text() == (
        "Projet : absent. Déplacez d'abord les rejets et, si nécessaire, "
        "renommez les photographies dans le panneau ci-dessus pour créer "
        "le projet Metashape."
    )
    assert panel.create_psx_button.toolTip() == (
        "Déplacez d'abord les rejets et, si nécessaire, renommez les "
        "photographies dans le panneau ci-dessus avant de créer le projet "
        "Metashape."
    )
    assert panel.open_psx_button.toolTip() == (
        "Aucun projet Metashape (.psx) existant : déplacez d'abord les rejets "
        "et, si nécessaire, renommez les photographies dans le panneau "
        "ci-dessus, puis créez le projet avec « Créer et ouvrir dans "
        "Metashape »."
    )


def test_metashape_activity_row_project_state_and_log_link(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    panel = win.metashape_panel
    panel._executable = Path("metashape.exe")
    monkeypatch.setattr(
        metashape_launcher, "has_exploitable_preparation", lambda *_a, **_kw: True
    )
    open_state = {"value": False}
    monkeypatch.setattr(
        metashape_launcher,
        "is_project_open",
        lambda *_a, **_kw: open_state["value"],
    )
    psx = dataset_dir / "dataset.psx"

    panel.refresh_buttons()
    assert panel.metashape_status_label.text() == "Détection de Metashape…"
    assert "prêt" in panel.metashape_project_label.text()
    assert panel.metashape_project_label.text() != panel.metashape_status_label.text()
    assert panel.metashape_activity_bar.isHidden()
    assert panel.metashape_stage_label.isHidden()
    assert panel.metashape_log_label.isHidden()
    assert not panel.open_psx_button.isEnabled()
    assert "Aucun projet Metashape" in panel.open_psx_button.toolTip()

    started: list[str] = []

    def fake_start(task, _worker, *_a, **_kw) -> bool:
        started.append(str(task))
        return True

    monkeypatch.setattr(win.coordinator, "start", fake_start)
    panel.create_psx_button.click()
    assert started
    assert not panel.metashape_activity_bar.isHidden()
    assert panel.metashape_activity_bar.minimum() == 0
    assert panel.metashape_activity_bar.maximum() == 0
    assert not panel.metashape_stage_label.isHidden()
    assert panel.metashape_stage_label.text() == "Création du projet Metashape en cours…"
    assert "cours" in panel.metashape_project_label.text()

    win.progress_panel.stage_label.setText("SENTINELLE")
    panel._on_metashape_progress("Import headless en cours…")
    assert panel.metashape_stage_label.text() == "Import headless en cours…"
    assert win.progress_panel.stage_label.text() == "SENTINELLE"
    assert win.status_message_label.text() == "Import headless en cours…"

    psx.write_text("psx", encoding="utf-8")
    open_state["value"] = True
    panel.refresh_buttons()
    assert "ouvert" in panel.metashape_project_label.text()
    open_state["value"] = False
    panel.refresh_buttons()
    assert "prêt" in panel.metashape_project_label.text()

    log_path = dataset_dir / "_prep" / "metashape_import.log"
    win.coordinator._active_task = WorkerTask.METASHAPE
    partial = make_metashape_result(
        success=True,
        has_warnings=True,
        imported_count=1,
        requested_count=2,
        psx_path=psx,
        message=(
            "Projet créé avec avertissement : 1/2 photographies importées\n"
            f"Détails consignés dans : {log_path}"
        ),
    )
    panel._on_metashape_result(partial)
    panel._metashape_finished(True, partial.message)
    assert panel.metashape_activity_bar.isHidden()
    assert panel.metashape_stage_label.isHidden()
    assert "import partiel" in panel.metashape_project_label.text()
    assert not panel.metashape_log_label.isHidden()
    assert str(log_path) in panel.metashape_log_label.text()

    opened: list[QUrl] = []

    def fake_open(url: QUrl) -> bool:
        opened.append(url)
        return True

    monkeypatch.setattr(QDesktopServices, "openUrl", fake_open)
    panel.metashape_log_label.clicked.emit()
    assert opened
    assert Path(opened[0].toLocalFile()) == log_path

    win.coordinator._active_task = WorkerTask.METASHAPE
    panel._metashape_finished(False, "Échec de la création du projet")
    assert "échec" in panel.metashape_project_label.text()
    assert not panel.metashape_log_label.isHidden()


def test_exif_existing_export_badge_cache_and_merged_confirmation(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    panel = win.exif_panel
    export_path = (
        dataset_dir / "_prep" / "reports" / "geolocalisation_dataset_2026.csv"
    )
    calls: list[Path] = []

    def fake_existing_export(source, _cfg) -> Path:
        calls.append(Path(source))
        return export_path

    monkeypatch.setattr(exif_editor, "has_existing_gps_export", fake_existing_export)
    panel.refresh_gps_export_indicator(force=True)
    panel.refresh_enabled()
    panel.refresh_enabled()
    assert len(calls) == 1
    assert panel.exif_gps_export_label.text() == (
        "✓ Export GPS présent (geolocalisation_dataset_2026.csv)"
    )
    assert panel.exif_gps_export_label.toolTip() == str(export_path)

    opened: list[QUrl] = []

    def fake_open(url: QUrl) -> bool:
        opened.append(url)
        return True

    monkeypatch.setattr(QDesktopServices, "openUrl", fake_open)
    panel.exif_gps_export_label.clicked.emit()
    assert opened
    assert Path(opened[0].toLocalFile()) == export_path
    assert len(calls) == 1

    started: list[str] = []

    def fake_start(_task, worker, *_a, **_kw) -> bool:
        started.append(worker._operation)
        return True

    monkeypatch.setattr(win.coordinator, "start", fake_start)
    modal_dialogs.question_result = QMessageBox.Yes
    panel._exif_strip_gps()
    assert started == ["strip_gps"]
    assert len(calls) == 1
    assert len(modal_dialogs.recorded) == 1
    kind, title, text = modal_dialogs.recorded[0]
    assert (kind, title) == ("QMessageBox.question", "Suppression des GPS")
    assert "Un export GPS existe (geolocalisation_dataset_2026.csv)" in text
    assert "V1.1" not in text

    new_export = dataset_dir / "nouvel_export.csv"
    panel._exif_finished(
        make_exif_edit_summary(
            operation="export_gps", processed_count=1, export_file=new_export
        )
    )
    assert "nouvel_export.csv" in panel.exif_gps_export_label.text()
    assert len(calls) == 1


def test_exif_export_before_strip_yes_explains_stop(
    make_main_window,
    modal_dialogs: ModalDialogController,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(win, report)
    started: list[str] = []

    def fake_start(_task, worker, *_a, **_kw) -> bool:
        started.append(worker._operation)
        return True

    monkeypatch.setattr(win.coordinator, "start", fake_start)
    monkeypatch.setattr(exif_editor, "has_existing_gps_export", lambda *_a, **_kw: None)
    win.exif_panel.refresh_gps_export_indicator(force=True)
    assert "⚠ Aucun export GPS" in win.exif_panel.exif_gps_export_label.text()

    messages: list[tuple[str, object]] = []
    win.exif_panel.status_message.connect(
        lambda msg, tip: messages.append((msg, tip))
    )
    modal_dialogs.question_result = QMessageBox.Yes
    win.exif_panel._exif_strip_gps()

    assert started == ["export_gps"]
    assert any(
        kind == "QMessageBox.information" and title == "Export GPS avant suppression"
        for kind, title, _text in modal_dialogs.recorded
    )
    assert any("relancez « Supprimer les GPS »" in msg for msg, _tip in messages)
    assert [
        title
        for kind, title, _text in modal_dialogs.recorded
        if kind == "QMessageBox.question" and title == "Exporter les GPS"
    ] == []
