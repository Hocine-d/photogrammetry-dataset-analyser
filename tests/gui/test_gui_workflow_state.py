"""Tests purs (sans Qt) de gui/workflow_state.py."""

from __future__ import annotations

import ast
from pathlib import Path

from gui.workflow_state import (
    GPS_PERIMETER_ALL,
    GPS_PERIMETER_KEPT,
    LOCK_REASON_DUPLICATES,
    LOCK_REASON_PREPARED,
    LOCK_REASON_STALE,
    PREPARATION_CANCELLED,
    PREPARATION_NONE,
    PREPARATION_PREPARED,
    PREPARATION_PREPARED_WITH_ANOMALIES,
    WorkflowUiState,
    build_workflow_ui_state,
    lock_reason_menu_label,
    lock_reason_tooltip,
    model_lock_reason,
)


class _Model:
    def __init__(self, *, lock_reason=None, rejections_locked=False) -> None:
        self.lock_reason = lock_reason
        self.rejections_locked = rejections_locked


def test_workflow_state_module_is_pure_and_immutable() -> None:
    source = (Path(__file__).resolve().parents[2] / "gui" / "workflow_state.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")
    assert not any(name.startswith("PySide6") for name in imported)
    assert not any("worker_runner" in name for name in imported)
    assert set(imported) <= {"__future__", "dataclasses"}

    state = build_workflow_ui_state(has_report=True)
    assert isinstance(state, WorkflowUiState)
    try:
        state.has_report = False  # type: ignore[misc]
    except AttributeError as exc:
        assert exc.__class__.__name__ == "FrozenInstanceError"
    else:  # pragma: no cover - dataclass gelée
        raise AssertionError("WorkflowUiState doit être gelé")


def test_no_report_state_locks_everything() -> None:
    state = build_workflow_ui_state(has_report=False)
    assert state.dataset_state == "no_report"
    assert state.explorer_lock_reason is None
    assert state.explorer_read_only is False
    assert state.exports_enabled is False
    assert "Aucune analyse" in state.exports_tooltip
    assert state.prepare_enabled is False
    assert "Aucune analyse" in state.prepare_tooltip
    assert state.exif_actions_enabled is False
    assert state.gps_export_perimeter == GPS_PERIMETER_ALL
    assert state.exif_alert == ""
    assert state.metashape_alert == ""


def test_active_report_state_exports_available_and_prepare_enabled() -> None:
    state = build_workflow_ui_state(has_report=True)
    assert state.dataset_state == "active"
    assert state.explorer_lock_reason is None
    assert state.explorer_read_only is False
    assert state.explorer_banner == ""
    assert state.exports_enabled is True
    assert state.exports_tooltip == ""
    assert state.prepare_enabled is True
    assert state.exif_actions_enabled is True
    assert state.gps_export_perimeter == GPS_PERIMETER_ALL
    assert state.prepared is False
    assert state.export_stale_warning == ""


def test_worker_active_locks_exports_and_prepare_with_task_tooltip() -> None:
    state = build_workflow_ui_state(has_report=True, active_task_name="EXIF")
    assert state.dataset_state == "active"
    assert state.worker_active is True
    assert state.exports_enabled is False
    assert "EXIF" in state.exports_tooltip
    assert "cours" in state.exports_tooltip
    assert state.prepare_enabled is False
    assert "cours" in state.prepare_tooltip
    assert state.exif_actions_enabled is False


def test_prepared_states_lock_explorer_and_prepare_but_not_exports() -> None:
    for status, expected in (
        (PREPARATION_PREPARED, "prepared"),
        (PREPARATION_PREPARED_WITH_ANOMALIES, "prepared_with_anomalies"),
    ):
        state = build_workflow_ui_state(
            has_report=True, preparation_status=status
        )
        assert state.dataset_state == expected
        assert state.prepared is True
        assert state.explorer_lock_reason == LOCK_REASON_PREPARED
        assert state.explorer_read_only is True
        assert "Préparation effectuée" in state.explorer_banner
        assert "verrouillée" in state.explorer_banner
        assert state.exports_enabled is True
        assert state.prepare_enabled is False
        assert "déjà effectuée" in state.prepare_tooltip
        assert state.exif_actions_enabled is True
        assert state.gps_export_perimeter == GPS_PERIMETER_KEPT
        assert state.exif_alert == ""
        assert state.metashape_alert == ""


def test_cancelled_preparation_unlocks_explorer_and_prepare() -> None:
    state = build_workflow_ui_state(
        has_report=True, preparation_status=PREPARATION_CANCELLED
    )
    assert state.dataset_state == "preparation_cancelled"
    assert state.is_preparation_cancelled is True
    assert state.prepared is False
    assert state.explorer_lock_reason is None
    assert state.explorer_read_only is False
    assert state.prepare_enabled is True
    assert state.gps_export_perimeter == GPS_PERIMETER_ALL


def test_stale_state_locks_explorer_disables_prepare_and_warns_exports() -> None:
    state = build_workflow_ui_state(has_report=True, analysis_stale=True)
    assert state.dataset_state == "stale"
    assert state.explorer_lock_reason == LOCK_REASON_STALE
    assert state.explorer_read_only is True
    assert "Analyse obsolète" in state.explorer_banner
    assert state.prepare_enabled is False
    assert "relancez l'analyse" in state.prepare_tooltip
    assert state.exports_enabled is True
    assert "Analyse obsolète" in state.export_stale_warning
    assert state.gps_export_perimeter == GPS_PERIMETER_ALL
    assert "analyse obsolète" in state.exif_alert.lower()
    assert state.metashape_alert == ""


def test_keep_names_stale_alerts_on_metashape_and_exif() -> None:
    state = build_workflow_ui_state(
        has_report=True,
        preparation_status=PREPARATION_PREPARED,
        prepared_keep_names=True,
        analysis_stale=True,
    )
    assert state.dataset_state == "stale"
    assert state.prepared_with_keep_names is True
    assert state.gps_export_perimeter == GPS_PERIMETER_KEPT
    assert "noms conservés" in state.exif_alert
    assert "Metashape" in state.exif_alert
    assert "noms conservés" in state.metashape_alert
    assert "Metashape" in state.metashape_alert

    keep_only = build_workflow_ui_state(
        has_report=True,
        preparation_status=PREPARATION_PREPARED,
        prepared_keep_names=True,
    )
    assert "noms conservés" in keep_only.exif_alert
    assert keep_only.metashape_alert == ""


def test_lock_helpers_keep_duplicates_compatibility_and_reason_labels() -> None:
    assert model_lock_reason(_Model(rejections_locked=True)) == LOCK_REASON_DUPLICATES
    assert model_lock_reason(_Model(lock_reason=LOCK_REASON_PREPARED, rejections_locked=False)) == LOCK_REASON_PREPARED
    assert model_lock_reason(_Model(lock_reason=LOCK_REASON_STALE, rejections_locked=True)) == LOCK_REASON_STALE
    assert model_lock_reason(None) is None

    assert "Vue des doublons résolus" in lock_reason_tooltip(LOCK_REASON_DUPLICATES)
    assert "Préparation effectuée" in lock_reason_tooltip(LOCK_REASON_PREPARED)
    assert "Analyse obsolète" in lock_reason_tooltip(LOCK_REASON_STALE)
    assert lock_reason_menu_label(LOCK_REASON_DUPLICATES) == (
        "Rejet gelé dans la vue Doublons"
    )
    assert "préparation" in lock_reason_menu_label(LOCK_REASON_PREPARED).lower()
    assert "obsolète" in lock_reason_menu_label(LOCK_REASON_STALE).lower()


def test_unknown_preparation_status_is_treated_as_none() -> None:
    state = build_workflow_ui_state(has_report=True, preparation_status="inconnu")
    assert state.dataset_state == "active"
    assert state.prepared is False
    assert build_workflow_ui_state(has_report=True, preparation_status=PREPARATION_NONE).prepare_enabled
