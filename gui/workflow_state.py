"""État d'interface dérivé du parcours (module pur, sans Qt).

Ce module ne doit importer ni PySide6 ni ``gui.worker_runner`` : il reçoit des
données simples (présence d'un rapport, tâche active, état de préparation,
obsolescence de l'analyse) et produit un ``WorkflowUiState`` immuable consommé
par ``MainWindow._sync_workflow_ui()`` et les panneaux.
"""
from __future__ import annotations

from dataclasses import dataclass

TASK_IDLE = "IDLE"
PREPARATION_NONE = "none"
PREPARATION_PREPARED = "prepared"
PREPARATION_PREPARED_WITH_ANOMALIES = "prepared_with_anomalies"
PREPARATION_CANCELLED = "cancelled"

LOCK_REASON_DUPLICATES = "duplicates"
LOCK_REASON_PREPARED = "prepared"
LOCK_REASON_STALE = "stale"

GPS_PERIMETER_ALL = "Coordonnées GPS de toutes les photographies à la racine"
GPS_PERIMETER_KEPT = "Photos conservées à la racine"

_DATASET_NO_REPORT = "no_report"
_DATASET_ACTIVE = "active"
_DATASET_PREPARED = "prepared"
_DATASET_PREPARED_WITH_ANOMALIES = "prepared_with_anomalies"
_DATASET_PREPARATION_CANCELLED = "preparation_cancelled"
_DATASET_STALE = "stale"

_BUSY_EXPORT_TOOLTIPS = {
    "ANALYSIS": "Analyse en cours : attendez sa fin avant d'exporter.",
    "PREPARATION": "Préparation en cours : attendez sa fin avant d'exporter.",
    "METASHAPE": "Opération Metashape en cours : attendez sa fin avant d'exporter.",
    "EXIF": "Opération EXIF en cours : attendez sa fin avant d'exporter.",
}
_DEFAULT_BUSY_EXPORT_TOOLTIP = (
    "Une opération est en cours : attendez sa fin avant d'exporter."
)
_NO_REPORT_TOOLTIP = "Aucune analyse disponible : lancez d'abord une analyse."
_STALE_PREPARE_TOOLTIP = (
    "Les fichiers ont été modifiés depuis l'analyse : relancez l'analyse "
    "avant de préparer le dataset."
)
_BUSY_PREPARE_TOOLTIP = (
    "Une opération est en cours : attendez sa fin avant de préparer le dataset."
)
_PREPARED_PREPARE_TOOLTIP = (
    "Préparation déjà effectuée : consultez le bilan ci-dessous ou relancez une analyse."
)
_PREPARED_BANNER = (
    "Préparation effectuée — noms affichés d'origine, modification des statuts verrouillée."
)
_STALE_BANNER = (
    "Analyse obsolète — les fichiers ont été modifiés depuis l'analyse : consultation "
    "seule, relancez l'analyse pour modifier les statuts."
)
_STALE_EXPORT_WARNING = (
    "Analyse obsolète : les exports reflètent l'analyse antérieure ; relancez "
    "l'analyse pour actualiser les données."
)


@dataclass(frozen=True, slots=True)
class WorkflowUiState:
    """Vue dérivée et immuable de l'état du parcours pour l'interface."""

    dataset_state: str
    active_task: str
    worker_active: bool
    can_cancel: bool
    has_report: bool
    analysis_stale: bool
    prepared: bool
    prepared_with_keep_names: bool
    explorer_lock_reason: str | None
    explorer_read_only: bool
    explorer_banner: str
    exports_enabled: bool
    exports_tooltip: str
    export_stale_warning: str
    prepare_enabled: bool
    prepare_tooltip: str
    exif_actions_enabled: bool
    exif_tooltip: str
    gps_export_perimeter: str
    exif_alert: str
    metashape_alert: str

    @property
    def is_prepared(self) -> bool:
        return self.dataset_state in (_DATASET_PREPARED, _DATASET_PREPARED_WITH_ANOMALIES)

    @property
    def is_preparation_cancelled(self) -> bool:
        return self.dataset_state == _DATASET_PREPARATION_CANCELLED


def _task_name(active_task: object, active_task_name: object | None) -> str:
    raw = active_task_name if active_task_name is not None else active_task
    if raw is None:
        return TASK_IDLE
    name = getattr(raw, "name", None)
    if isinstance(name, str):
        return name
    return str(raw)


def build_workflow_ui_state(
    *,
    has_report: bool,
    preparation_status: str = PREPARATION_NONE,
    analysis_stale: bool = False,
    active_task: object = TASK_IDLE,
    active_task_name: object | None = None,
    can_cancel: bool = False,
    prepared_keep_names: bool = False,
    is_thread_running: bool = False,
) -> WorkflowUiState:
    """Dérive l'état UI complet à partir d'entrées simples et pures."""
    task = _task_name(active_task, active_task_name)
    worker_active = task != TASK_IDLE or bool(is_thread_running)
    has_report = bool(has_report)
    stale = bool(analysis_stale) and has_report
    status = str(preparation_status or PREPARATION_NONE)
    if status not in (
        PREPARATION_NONE,
        PREPARATION_PREPARED,
        PREPARATION_PREPARED_WITH_ANOMALIES,
        PREPARATION_CANCELLED,
    ):
        status = PREPARATION_NONE
    prepared = has_report and status in (
        PREPARATION_PREPARED,
        PREPARATION_PREPARED_WITH_ANOMALIES,
    )
    prepared_keep = bool(prepared and prepared_keep_names)

    if not has_report:
        dataset_state = _DATASET_NO_REPORT
    elif stale:
        dataset_state = _DATASET_STALE
    elif status == PREPARATION_PREPARED:
        dataset_state = _DATASET_PREPARED
    elif status == PREPARATION_PREPARED_WITH_ANOMALIES:
        dataset_state = _DATASET_PREPARED_WITH_ANOMALIES
    elif status == PREPARATION_CANCELLED:
        dataset_state = _DATASET_PREPARATION_CANCELLED
    else:
        dataset_state = _DATASET_ACTIVE

    if stale:
        lock_reason = LOCK_REASON_STALE
        banner = _STALE_BANNER
    elif prepared:
        lock_reason = LOCK_REASON_PREPARED
        banner = _PREPARED_BANNER
    else:
        lock_reason = None
        banner = ""

    exports_enabled = has_report and not worker_active
    if not has_report:
        exports_tooltip = _NO_REPORT_TOOLTIP
    elif worker_active:
        exports_tooltip = _BUSY_EXPORT_TOOLTIPS.get(task, _DEFAULT_BUSY_EXPORT_TOOLTIP)
    else:
        exports_tooltip = ""

    if not has_report:
        prepare_enabled = False
        prepare_tooltip = _NO_REPORT_TOOLTIP
    elif stale:
        prepare_enabled = False
        prepare_tooltip = _STALE_PREPARE_TOOLTIP
    elif worker_active:
        prepare_enabled = False
        prepare_tooltip = _BUSY_PREPARE_TOOLTIP
    elif prepared:
        prepare_enabled = False
        prepare_tooltip = _PREPARED_PREPARE_TOOLTIP
    else:
        prepare_enabled = True
        prepare_tooltip = ""

    exif_actions_enabled = has_report and not worker_active
    if not has_report:
        exif_tooltip = _NO_REPORT_TOOLTIP
    elif worker_active:
        exif_tooltip = _BUSY_EXPORT_TOOLTIPS.get(task, _DEFAULT_BUSY_EXPORT_TOOLTIP)
    else:
        exif_tooltip = ""

    if worker_active and not has_report:
        exports_tooltip = _NO_REPORT_TOOLTIP
        exif_tooltip = _NO_REPORT_TOOLTIP

    gps_perimeter = GPS_PERIMETER_KEPT if prepared else GPS_PERIMETER_ALL
    export_warning = _STALE_EXPORT_WARNING if stale else ""

    if prepared_keep and stale:
        exif_alert = (
            "Alerte : analyse obsolète après une préparation avec noms conservés — "
            "les suppressions EXIF peuvent invalider l'analyse et l'identité des "
            "fichiers pour Metashape. Relancez l'analyse."
        )
    elif prepared_keep:
        exif_alert = (
            "Avertissement : noms conservés à la préparation — les suppressions EXIF "
            "modifient les fichiers d'origine et peuvent affecter l'identité attendue "
            "par Metashape."
        )
    elif stale:
        exif_alert = (
            "Avertissement : analyse obsolète — les suppressions EXIF modifieront encore "
            "les fichiers ; relancez l'analyse ensuite."
        )
    else:
        exif_alert = ""

    if prepared_keep and stale:
        metashape_alert = (
            "Alerte : analyse obsolète après une préparation avec noms conservés — "
            "l'identité des fichiers réutilisée par Metashape peut ne plus correspondre "
            "au plan. Relancez l'analyse avant d'ouvrir le projet."
        )
    else:
        metashape_alert = ""

    return WorkflowUiState(
        dataset_state=dataset_state,
        active_task=task,
        worker_active=worker_active,
        can_cancel=bool(can_cancel),
        has_report=has_report,
        analysis_stale=stale,
        prepared=prepared,
        prepared_with_keep_names=prepared_keep,
        explorer_lock_reason=lock_reason,
        explorer_read_only=lock_reason is not None,
        explorer_banner=banner,
        exports_enabled=exports_enabled,
        exports_tooltip=exports_tooltip,
        export_stale_warning=export_warning,
        prepare_enabled=prepare_enabled,
        prepare_tooltip=prepare_tooltip,
        exif_actions_enabled=exif_actions_enabled,
        exif_tooltip=exif_tooltip,
        gps_export_perimeter=gps_perimeter,
        exif_alert=exif_alert,
        metashape_alert=metashape_alert,
    )


derive_workflow_ui_state = build_workflow_ui_state


def lock_reason_tooltip(reason: str | None) -> str:
    """Infobulle explicative d'un verrouillage de rejets."""
    if reason == LOCK_REASON_DUPLICATES:
        return (
            "Vue des doublons résolus : le rejet est gelé ici. "
            "Utilisez un autre filtre ou le tableau sans ce filtre."
        )
    if reason == LOCK_REASON_PREPARED:
        return (
            "Préparation effectuée : noms affichés d'origine, modification des statuts "
            "verrouillée. Relancez une analyse pour modifier les décisions."
        )
    if reason == LOCK_REASON_STALE:
        return (
            "Analyse obsolète : la modification des statuts est verrouillée. "
            "Relancez l'analyse pour décider à nouveau."
        )
    return "Modification des statuts verrouillée."


def lock_reason_menu_label(reason: str | None) -> str:
    """Libellé d'action de menu pour un rejet gelé selon sa cause."""
    if reason == LOCK_REASON_DUPLICATES:
        return "Rejet gelé dans la vue Doublons"
    if reason == LOCK_REASON_PREPARED:
        return "Rejet gelé (préparation effectuée)"
    if reason == LOCK_REASON_STALE:
        return "Rejet gelé (analyse obsolète)"
    return "Rejet gelé (lecture seule)"


def model_lock_reason(model: object) -> str | None:
    """Lit ``lock_reason`` sur un proxy, avec repli sur l'ancien booléen."""
    if model is None:
        return None
    reason = getattr(model, "lock_reason", None)
    if isinstance(reason, str) and reason:
        return reason
    if bool(getattr(model, "rejections_locked", False)):
        return LOCK_REASON_DUPLICATES
    return None
