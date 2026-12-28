"""Tests du Lot 5 : détection légère d'artefacts et raccourcis de l'écran Source."""
from __future__ import annotations

import copy
import os
import sys
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

import gui.source_artifacts as source_artifacts_module
from gui.source_artifacts import (
    PsxProject,
    PsxRejection,
    SourceArtifacts,
    detect_source_artifacts,
)
from gui.worker_runner import WorkerTask
from gui.workers import AnalysisWorker, MetashapeWorker
from tests.factories import (
    make_operation,
    make_photo,
    make_preparation_summary,
    make_report,
)

_PSX_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<document version="1.2.0" path="{projectname}.files/project.zip"/>\n'
)


def _touch(path: Path, text: str = "{}") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_psx(
    folder: Path,
    name: str,
    *,
    mtime_ns: int | None = None,
    with_files: bool = True,
    content: str | bytes = _PSX_XML,
) -> Path:
    psx = folder / name
    psx.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        psx.write_bytes(content)
    else:
        psx.write_text(content, encoding="utf-8")
    if with_files:
        (folder / f"{name[:-4]}.files").mkdir(exist_ok=True)
    if mtime_ns is not None:
        os.utime(psx, ns=(mtime_ns, mtime_ns))
    return psx


def _make_dir_link(target: Path, link: Path) -> None:
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def _remove_dir_link(link: Path) -> None:
    if not os.path.lexists(link):
        return
    if sys.platform == "win32":
        os.rmdir(link)
    else:
        link.unlink()


def _write_prep_artifacts(folder: Path) -> None:
    _touch(folder / "_prep" / "preparation_plan.json", "{}")
    _touch(folder / "_prep" / "rename_mapping.csv", "source_relative_path\n")


def _prepare_source(window, folder: Path) -> None:
    window.source_panel.folder_edit.setText(str(folder))
    window.source_panel.stop_scan_timer()
    window.source_panel.update_candidate_count()


# ---------------------------------------------------------------------------
# Détection pure (sans Qt)
# ---------------------------------------------------------------------------


def test_source_artifacts_dataclass_is_frozen_and_slots() -> None:
    artifacts = SourceArtifacts(folder=Path("dataset"))
    assert not hasattr(artifacts, "__dict__")
    assert artifacts.has_any is False
    assert artifacts.psx_projects == ()
    assert artifacts.ignored_psx == ()
    assert artifacts.psx_files == ()
    with pytest.raises(FrozenInstanceError):
        artifacts.has_plan = True  # type: ignore[misc]
    project = PsxProject(name="site.psx", modified_ns=1, matches_folder=True)
    assert not hasattr(project, "__dict__")
    with pytest.raises(FrozenInstanceError):
        project.name = "autre.psx"  # type: ignore[misc]
    rejection = PsxRejection(name="notes.psx", reason="format non reconnu")
    assert not hasattr(rejection, "__dict__")
    with pytest.raises(FrozenInstanceError):
        rejection.reason = "x"  # type: ignore[misc]


def test_detect_source_artifacts_empty_and_missing(tmp_path: Path) -> None:
    folder = tmp_path / "vide"
    folder.mkdir()
    assert detect_source_artifacts(folder, {}).has_any is False
    assert detect_source_artifacts(tmp_path / "absent", {}).has_any is False


def test_detect_source_artifacts_ignores_reports_only_and_tracks_plan_mapping(
    tmp_path: Path, default_cfg
) -> None:
    folder = tmp_path / "dataset"
    folder.mkdir()
    # _prep/reports (exports de rapports) n'est pas un artefact de préparation.
    _touch(folder / "_prep" / "reports" / "rapport.html", "<html></html>")
    assert detect_source_artifacts(folder, default_cfg).has_any is False

    _touch(folder / "_prep" / "preparation_plan.json")
    only_plan = detect_source_artifacts(folder, default_cfg)
    assert only_plan.has_plan is True
    assert only_plan.has_mapping is False
    assert only_plan.has_prep_artifacts is True
    assert only_plan.resume_possible is False
    assert only_plan.prep_dir_rel == "_prep"

    _touch(folder / "_prep" / "rename_mapping.csv", "source_relative_path\n")
    both = detect_source_artifacts(folder, default_cfg)
    assert both.has_plan is True
    assert both.has_mapping is True
    assert both.resume_possible is True


def test_detect_source_artifacts_custom_prep_dir_and_invalid_config(
    tmp_path: Path, default_cfg
) -> None:
    folder = tmp_path / "dataset"
    folder.mkdir()
    _touch(folder / "prep_alt" / "preparation_plan.json")
    _touch(folder / "prep_alt" / "rename_mapping.csv", "source_relative_path\n")
    _touch(folder / "_prep" / "preparation_plan.json")

    cfg = copy.deepcopy(default_cfg)
    cfg["preparation"]["prep_dir"] = "prep_alt"
    art = detect_source_artifacts(folder, cfg)
    assert art.prep_dir_rel == "prep_alt"
    assert art.resume_possible is True

    bad = copy.deepcopy(default_cfg)
    bad["preparation"]["prep_dir"] = "../hors"
    bad_art = detect_source_artifacts(folder, bad)
    assert bad_art.has_prep_artifacts is False
    assert bad_art.has_any is False


def test_detect_source_artifacts_psx_files_root_regular_sorted(tmp_path: Path) -> None:
    folder = tmp_path / "dataset"
    folder.mkdir()
    _write_psx(folder, "site.psx", mtime_ns=1_000_000_000)
    _write_psx(folder, "Album.PSX", mtime_ns=2_000_000_000)
    (folder / "dossier.psx").mkdir()
    _write_psx(folder / "sous", "interne.psx")
    _touch(folder / "notes.txt", "x")

    art = detect_source_artifacts(folder, {})
    assert art.psx_files == ("Album.PSX", "site.psx")
    assert [project.matches_folder for project in art.psx_projects] == [False, False]
    assert art.psx_projects[0].modified_ns == 2_000_000_000
    assert art.ignored_psx == ()
    assert art.has_any is True


def test_detect_source_artifacts_psx_validation_and_tolerance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "dataset"
    folder.mkdir()
    _write_psx(folder, "valide.psx", mtime_ns=1_000_000_000)
    tolerant_content = (
        "\ufeff  "
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<document version="9.9.9" path="{projectname}.FILES\\PROJECT.ZIP"/>'
    )
    _write_psx(
        folder,
        "Tolerant.PSX",
        mtime_ns=2_000_000_000,
        content=tolerant_content,
    )
    _write_psx(folder, "texte.psx", with_files=False, content="pas un projet")
    _write_psx(folder, "vide.psx", with_files=False, content="")
    _write_psx(
        folder,
        "mauvais_root.psx",
        content='<?xml version="1.0"?><racine path="{projectname}.files/'
        'project.zip"/>',
    )
    _write_psx(
        folder,
        "sans_path.psx",
        content='<?xml version="1.0"?><document version="1.2.0"/>',
    )
    _write_psx(
        folder,
        "mauvais_path.psx",
        content='<?xml version="1.0"?><document version="1.2.0" '
        'path="{projectname}.files/autre.zip"/>',
    )
    _write_psx(
        folder,
        "doctype.psx",
        content='<!DOCTYPE document><document version="1.2.0" '
        'path="{projectname}.files/project.zip"/>',
    )
    oversized = _PSX_XML.encode("utf-8") + b" " * (64 * 1024)
    _write_psx(folder, "trop_gros.psx", content=oversized)
    _write_psx(folder, "orphelin.psx", with_files=False)
    _write_psx(folder, "fichier.psx", with_files=False)
    (folder / "fichier.files").write_text("pas un dossier", encoding="utf-8")

    art = detect_source_artifacts(folder, {})
    assert art.psx_files == ("Tolerant.PSX", "valide.psx")
    assert art.psx_projects[0].matches_folder is False
    reasons = {item.name: item.reason for item in art.ignored_psx}
    for name in (
        "texte.psx",
        "vide.psx",
        "mauvais_root.psx",
        "sans_path.psx",
        "mauvais_path.psx",
        "doctype.psx",
        "trop_gros.psx",
    ):
        assert reasons[name] == "format non reconnu"
    assert reasons["orphelin.psx"] == "dossier orphelin.files manquant"
    assert reasons["fichier.psx"] == "dossier fichier.files manquant"
    assert art.has_any is True

    original_read = source_artifacts_module._read_psx_bytes

    def _fake_read(path: Path) -> bytes | None:
        if path.name == "valide.psx":
            return None
        return original_read(path)

    monkeypatch.setattr(source_artifacts_module, "_read_psx_bytes", _fake_read)
    unreadable = detect_source_artifacts(folder, {})
    assert unreadable.psx_files == ("Tolerant.PSX",)
    unreadable_reasons = {item.name: item.reason for item in unreadable.ignored_psx}
    assert unreadable_reasons["valide.psx"] == "fichier illisible"


def test_detect_source_artifacts_psx_ordering_folder_match_then_recency(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "Site"
    folder.mkdir()
    _write_psx(folder, "site.psx", mtime_ns=100)
    _write_psx(folder, "alpha.psx", mtime_ns=300)
    _write_psx(folder, "zeta.psx", mtime_ns=200)
    _write_psx(folder, "beta.psx", mtime_ns=300)

    art = detect_source_artifacts(folder, {})
    assert art.psx_files == ("site.psx", "alpha.psx", "beta.psx", "zeta.psx")
    assert [project.matches_folder for project in art.psx_projects] == [
        True,
        False,
        False,
        False,
    ]

    other = tmp_path / "Autre"
    other.mkdir()
    _write_psx(other, "alpha.psx", mtime_ns=300)
    _write_psx(other, "zeta.psx", mtime_ns=200)
    _write_psx(other, "beta.psx", mtime_ns=300)
    other_art = detect_source_artifacts(other, {})
    assert other_art.psx_files == ("alpha.psx", "beta.psx", "zeta.psx")
    assert not any(project.matches_folder for project in other_art.psx_projects)


def test_detect_source_artifacts_psx_accepts_files_dir_link(tmp_path: Path) -> None:
    folder = tmp_path / "dataset"
    folder.mkdir()
    target = tmp_path / "stockage_projets"
    target.mkdir()
    link = folder / "site.files"
    _make_dir_link(target, link)
    try:
        _write_psx(folder, "site.psx", with_files=False)
        art = detect_source_artifacts(folder, {})
        assert art.psx_files == ("site.psx",)
        assert art.psx_projects[0].matches_folder is False
        assert art.ignored_psx == ()
    finally:
        _remove_dir_link(link)


def test_detect_source_artifacts_psx_uses_extended_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "dataset"
    folder.mkdir()
    _write_psx(folder, "site.psx")
    calls: list[Path] = []
    original = source_artifacts_module.file_operations.extended_path

    def _spy(path: Path) -> Path:
        calls.append(Path(path))
        return original(path)

    monkeypatch.setattr(
        source_artifacts_module.file_operations, "extended_path", _spy
    )
    art = detect_source_artifacts(folder, {})
    assert art.psx_files == ("site.psx",)
    assert folder in calls
    assert folder / "site.psx" in calls
    assert folder / "site.files" in calls


def test_detect_source_artifacts_ignored_only_has_any(tmp_path: Path) -> None:
    folder = tmp_path / "dataset"
    folder.mkdir()
    _write_psx(folder, "notes.psx", with_files=False, content="x")

    art = detect_source_artifacts(folder, {})
    assert art.psx_projects == ()
    assert art.psx_files == ()
    assert art.ignored_psx == (
        PsxRejection(name="notes.psx", reason="format non reconnu"),
    )
    assert art.has_any is True
    assert art.has_prep_artifacts is False


# ---------------------------------------------------------------------------
# Bandeau d'artefacts de SourcePanel et verrouillages
# ---------------------------------------------------------------------------


def test_source_panel_artifacts_bar_states_and_buttons(
    make_main_window, fake_exiftool_client, dataset_dir: Path
) -> None:
    _write_psx(dataset_dir, "site.psx")
    _write_prep_artifacts(dataset_dir)
    win = make_main_window(exiftool_client=fake_exiftool_client)
    win.show()
    panel = win.source_panel
    assert panel.artifacts_bar.isHidden()

    _prepare_source(win, dataset_dir)
    assert panel.artifacts_bar.isVisible()
    assert panel.artifacts_state_label.text() == "Dossier ouvert (non analysé)"
    summary = panel.artifacts_summary_label.text()
    assert "preparation_plan.json" in summary
    assert "rename_mapping.csv" in summary
    assert "site.psx" in summary
    assert panel.prep_resume_button.isVisible()
    assert panel.prep_resume_button.text() == "Analyser et reprendre la préparation…"
    assert "analyse" in panel.prep_resume_button.toolTip().lower()
    assert panel.open_psx_button.isVisible()
    assert panel.open_psx_button.text() == "Ouvrir le projet Metashape"
    assert not panel.open_psx_button.isEnabled()
    assert "n'est pas détecté" in panel.open_psx_button.toolTip()
    assert win.session.report is None

    # Metashape détecté : le raccourci .psx devient actif.
    win.metashape_panel._executable = Path("metashape.exe")
    panel.refresh_enabled()
    assert panel.open_psx_button.isEnabled()
    assert "site.psx" in panel.open_psx_button.toolTip()

    # Rapport correspondant : badge « Dataset analysé » et libellé de reprise.
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win._analysis_finished(report)
    assert panel.artifacts_state_label.text() == "Dataset analysé"
    assert panel.prep_resume_button.text() == "Aller à la préparation (reprise)"

    # Préparation terminée : le raccourci devient un accès au bilan.
    summary_ok = make_preparation_summary(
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
    win.preparation_panel._preparation_finished(summary_ok)
    assert panel.prep_resume_button.text() == "Voir le bilan de la préparation"

    win._reset_analysis_state()
    assert panel.artifacts_state_label.text() == "Dossier ouvert (non analysé)"
    assert panel.prep_resume_button.text() == "Analyser et reprendre la préparation…"

    # Effacement du dossier : bandeau masqué sans attendre le debounce.
    panel.folder_edit.setText("")
    assert panel.artifacts_bar.isHidden()


def test_source_panel_artifacts_shortcuts_locked_while_busy(
    make_main_window, fake_exiftool_client, dataset_dir: Path
) -> None:
    _write_prep_artifacts(dataset_dir)
    _write_psx(dataset_dir, "site.psx")
    win = make_main_window(exiftool_client=fake_exiftool_client)
    win.show()
    win.metashape_panel._executable = Path("metashape.exe")
    _prepare_source(win, dataset_dir)
    panel = win.source_panel
    assert panel.prep_resume_button.isEnabled()
    assert panel.open_psx_button.isEnabled()

    win.coordinator.busy_changed.emit(WorkerTask.ANALYSIS)
    assert not panel.prep_resume_button.isEnabled()
    assert "cours" in panel.prep_resume_button.toolTip()
    assert not panel.open_psx_button.isEnabled()
    assert "cours" in panel.open_psx_button.toolTip()

    win.coordinator.busy_changed.emit(WorkerTask.IDLE)
    assert panel.prep_resume_button.isEnabled()
    assert panel.open_psx_button.isEnabled()
    assert "site.psx" in panel.open_psx_button.toolTip()


def test_source_panel_banner_caps_psx_summary_and_mentions_ignored(
    make_main_window, fake_exiftool_client, dataset_dir: Path
) -> None:
    _write_psx(dataset_dir, "album.psx", mtime_ns=1_000_000_000)
    _write_psx(dataset_dir, "site.psx", mtime_ns=2_000_000_000)
    _write_psx(dataset_dir, "gamma.psx", mtime_ns=3_000_000_000)
    _write_psx(dataset_dir, "notes.psx", with_files=False, content="x")
    win = make_main_window(exiftool_client=fake_exiftool_client)
    win.show()
    win.metashape_panel._executable = Path("metashape.exe")
    _prepare_source(win, dataset_dir)
    panel = win.source_panel

    summary = panel.artifacts_summary_label.text()
    assert summary == (
        "Artefacts détectés — Projets Metashape : gamma.psx, site.psx (+ 1 autre)"
        " — 1 fichier .psx ignoré"
    )
    assert "album.psx" not in summary
    tooltip = panel.artifacts_summary_label.toolTip()
    assert "album.psx" in tooltip
    assert "gamma.psx (le plus récent)" in tooltip.splitlines()
    assert "site.psx" in tooltip.splitlines()
    assert "notes.psx : format non reconnu" in tooltip
    assert panel.open_psx_button.text() == "Choisir un projet Metashape…"
    button_tooltip = panel.open_psx_button.toolTip()
    assert "3 projets Metashape" in button_tooltip
    assert "1 fichier .psx ignoré" in button_tooltip


def test_source_panel_banner_shows_ignored_psx_without_open_button(
    make_main_window, fake_exiftool_client, dataset_dir: Path
) -> None:
    _write_psx(dataset_dir, "notes.psx", with_files=False, content="x")
    _write_psx(dataset_dir, "orphelin.psx", with_files=False)
    win = make_main_window(exiftool_client=fake_exiftool_client)
    win.show()
    win.metashape_panel._executable = Path("metashape.exe")
    _prepare_source(win, dataset_dir)
    panel = win.source_panel

    assert panel.artifacts_bar.isVisible()
    assert panel.artifacts_state_label.text() == "Dossier ouvert (non analysé)"
    assert panel.artifacts_summary_label.text() == (
        "Artefacts détectés — Projet Metashape : aucun projet valide — "
        "2 fichiers .psx ignorés (détails dans l'infobulle)"
    )
    tooltip = panel.artifacts_summary_label.toolTip()
    assert "notes.psx : format non reconnu" in tooltip
    assert "orphelin.psx : dossier orphelin.files manquant" in tooltip
    assert panel.open_psx_button.isHidden()
    assert panel.prep_resume_button.isHidden()

    (dataset_dir / "orphelin.psx").unlink()
    _prepare_source(win, dataset_dir)
    assert panel.artifacts_summary_label.text() == (
        "Artefacts détectés — Projet Metashape : aucun projet valide — "
        "1 fichier .psx ignoré (format non reconnu)"
    )


def test_source_panel_multiple_psx_menu_folder_match_first_and_selection(
    make_main_window,
    fake_exiftool_client,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_psx(dataset_dir, f"{dataset_dir.name}.psx", mtime_ns=4_000_000_000)
    recent = _write_psx(dataset_dir, "recent.psx", mtime_ns=3_000_000_000)
    _write_psx(dataset_dir, "older.psx", mtime_ns=2_000_000_000)
    win = make_main_window(exiftool_client=fake_exiftool_client)
    win.show()
    win.metashape_panel._executable = Path("metashape.exe")
    _prepare_source(win, dataset_dir)
    panel = win.source_panel
    assert panel.open_psx_button.text() == "Choisir un projet Metashape…"
    assert panel.open_psx_button.isEnabled()

    menu = panel._build_psx_menu()
    actions = menu.actions()
    assert [action.data() for action in actions] == [
        f"{dataset_dir.name}.psx",
        "recent.psx",
        "older.psx",
    ]
    assert "nom du dossier" in actions[0].text()
    assert "modifié le" in actions[0].text()
    assert "nom du dossier" not in actions[1].text()
    assert "nom du dossier" not in actions[2].text()
    menu.deleteLater()
    tooltip_lines = panel.artifacts_summary_label.toolTip().splitlines()
    assert f"{dataset_dir.name}.psx (nom du dossier)" in tooltip_lines
    assert "recent.psx" in tooltip_lines
    assert "older.psx" in tooltip_lines
    assert not any("le plus récent" in line for line in tooltip_lines)

    emitted: list[Path] = []
    panel.open_psx_requested.disconnect(win._open_psx_from_source)
    panel.open_psx_requested.connect(emitted.append)

    monkeypatch.setattr(panel, "_exec_psx_menu", lambda menu: menu.actions()[1])
    panel.open_psx_button.click()
    assert emitted == [recent]
    assert win.session.report is None

    monkeypatch.setattr(panel, "_exec_psx_menu", lambda menu: None)
    panel.open_psx_button.click()
    assert emitted == [recent]


def test_source_panel_multiple_psx_without_folder_match_orders_by_mtime(
    make_main_window, fake_exiftool_client, dataset_dir: Path
) -> None:
    _write_psx(dataset_dir, "alpha.psx", mtime_ns=1_000_000_000)
    _write_psx(dataset_dir, "zeta.psx", mtime_ns=3_000_000_000)
    _write_psx(dataset_dir, "mid.psx", mtime_ns=2_000_000_000)
    win = make_main_window(exiftool_client=fake_exiftool_client)
    win.show()
    win.metashape_panel._executable = Path("metashape.exe")
    _prepare_source(win, dataset_dir)
    panel = win.source_panel
    menu = panel._build_psx_menu()
    actions = menu.actions()
    assert [action.data() for action in actions] == ["zeta.psx", "mid.psx", "alpha.psx"]
    assert all("nom du dossier" not in action.text() for action in actions)
    assert "plus récemment modifié" in panel.open_psx_button.toolTip()
    menu.deleteLater()


# ---------------------------------------------------------------------------
# Ouverture directe .psx (sans rapport)
# ---------------------------------------------------------------------------


def test_open_psx_shortcut_launches_direct_open_without_report(
    make_main_window,
    fake_exiftool_client,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_psx(dataset_dir, "site.psx")
    win = make_main_window(exiftool_client=fake_exiftool_client)
    win.show()
    win.metashape_panel._executable = Path("metashape.exe")
    _prepare_source(win, dataset_dir)
    assert win.source_panel.open_psx_button.isEnabled()

    captured: dict[str, object] = {}

    def _fake_start(task, worker, finished_slot, *, slots=None):
        captured["task"] = task
        captured["worker"] = worker
        captured["finished_slot"] = finished_slot
        captured["slots"] = slots
        return True

    monkeypatch.setattr(win.coordinator, "start", _fake_start)
    win.source_panel.open_psx_button.click()

    assert captured["task"] is WorkerTask.METASHAPE
    worker = captured["worker"]
    assert isinstance(worker, MetashapeWorker)
    assert worker._action == "open"
    assert worker._psx_path is not None
    assert worker._psx_path.name == "site.psx"
    assert worker._psx_path.parent.resolve() == dataset_dir.resolve()
    assert worker._source.resolve() == dataset_dir.resolve()
    assert win.session.report is None
    assert win.status_message_label.text() == "Ouverture de Metashape…"


def test_open_psx_shortcut_reports_missing_project_before_launch(
    make_main_window,
    fake_exiftool_client,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_psx(dataset_dir, "site.psx")
    win = make_main_window(exiftool_client=fake_exiftool_client)
    win.show()
    win.metashape_panel._executable = Path("metashape.exe")
    _prepare_source(win, dataset_dir)
    (dataset_dir / "site.psx").unlink()

    started: list[object] = []

    def fake_start(*a, **k) -> bool:
        started.append((a, k))
        return True

    monkeypatch.setattr(win.coordinator, "start", fake_start)
    win.source_panel.open_psx_button.click()

    assert started == []
    assert "introuvable" in win.status_message_label.text()
    assert win.source_panel.artifacts_bar.isHidden()


def test_metashape_panel_open_project_direct_guards(
    make_main_window,
    fake_exiftool_client,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_psx(dataset_dir, "site.psx")
    psx = dataset_dir / "site.psx"
    win = make_main_window(exiftool_client=fake_exiftool_client)
    win.show()
    started: list[object] = []

    def fake_start(*a, **k) -> bool:
        started.append((a, k))
        return True

    monkeypatch.setattr(win.coordinator, "start", fake_start)

    assert win.metashape_panel.open_project_direct(psx) is False
    assert started == []
    assert "n'est pas détecté" in win.status_message_label.text()

    win.metashape_panel._executable = Path("metashape.exe")
    assert win.metashape_panel.open_project_direct(dataset_dir / "site.txt") is False
    assert "invalide" in win.status_message_label.text()

    win.coordinator._active_task = WorkerTask.EXIF
    assert win.metashape_panel.open_project_direct(psx) is False
    assert "cours" in win.status_message_label.text()
    assert started == []


# ---------------------------------------------------------------------------
# Raccourci de reprise de préparation
# ---------------------------------------------------------------------------


def test_resume_shortcut_with_matching_report_opens_preparation_space(
    make_main_window,
    fake_exiftool_client,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_prep_artifacts(dataset_dir)
    win = make_main_window(exiftool_client=fake_exiftool_client)
    win.show()
    _prepare_source(win, dataset_dir)
    panel = win.source_panel
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    win._analysis_finished(report)
    win.go_to_space(0)
    assert panel.prep_resume_button.text() == "Aller à la préparation (reprise)"

    started: list[object] = []

    def fake_start(*a, **k) -> bool:
        started.append((a, k))
        return True

    monkeypatch.setattr(win.coordinator, "start", fake_start)
    panel.prep_resume_button.click()

    assert win.current_space == 2
    assert started == []
    assert win.session.report is report
    assert "Préparation existante détectée" in win.status_message_label.text()


def test_resume_shortcut_without_report_runs_analysis_then_opens_preparation_space(
    make_main_window,
    fake_exiftool_client,
    dataset_dir: Path,
    make_jpeg,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("photo_01.jpg")
    _write_prep_artifacts(dataset_dir)
    win = make_main_window(exiftool_client=fake_exiftool_client)
    win.show()
    _prepare_source(win, dataset_dir)
    panel = win.source_panel
    assert panel.prep_resume_button.text() == "Analyser et reprendre la préparation…"

    captured: dict[str, object] = {}

    def _fake_start(task, worker, finished_slot, *, slots=None):
        captured["task"] = task
        captured["worker"] = worker
        return True

    monkeypatch.setattr(win.coordinator, "start", _fake_start)
    panel.prep_resume_button.click()

    assert captured["task"] is WorkerTask.ANALYSIS
    assert isinstance(captured["worker"], AnalysisWorker)
    assert win._pending_space_after_analysis == 2
    assert win.session.report is None
    assert win.current_space == 0

    report = make_report(source_path=dataset_dir, photos=(make_photo("photo_01.jpg"),))
    win._analysis_finished(report)

    assert win.session.report is report
    assert win.current_space == 2
    assert win.space_stack.currentIndex() == 2
    assert win._pending_space_after_analysis is None
    assert "reprendre ou archiver" in win.status_message_label.text()


def test_resume_shortcut_analysis_start_failure_clears_pending_space(
    make_main_window,
    fake_exiftool_client,
    dataset_dir: Path,
    make_jpeg,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_jpeg("photo_01.jpg")
    _write_prep_artifacts(dataset_dir)
    win = make_main_window(exiftool_client=fake_exiftool_client)
    win.show()
    _prepare_source(win, dataset_dir)
    monkeypatch.setattr(win.coordinator, "start", lambda *a, **k: False)

    win.source_panel.prep_resume_button.click()

    assert win._pending_space_after_analysis is None
    assert "Impossible de démarrer l'analyse" in win.status_message_label.text()
    assert win.current_space == 0
