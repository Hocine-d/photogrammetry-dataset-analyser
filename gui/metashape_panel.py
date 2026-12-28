"""Bloc Photogrammétrie — détection et lancement de Metashape."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QWidget,
)

from core.exceptions import MetashapeNotFoundError, PreparationRefusedError
from gui.session import Session
from gui.ui_helpers import ClickableLabel, accent
from gui.worker_runner import WorkerCoordinator, WorkerTask
from gui.workers import MetashapeWorker
from gui.workflow_state import WorkflowUiState
from services import metashape_launcher

LOGGER = logging.getLogger(__name__)


class MetashapePanel(QGroupBox):
    """Panneau de l'espace 3 « Appliquer les rejets et renommer » (sous ``PreparationPanel``) : détection, création et ouverture de projet Metashape."""

    status_message = Signal(str, object)
    progress_text = Signal(str)

    def __init__(
        self,
        session: Session,
        coordinator: WorkerCoordinator,
        parent=None,
        *,
        dataset_name_provider: Callable[[], str] | None = None,
        start_worker: Callable | None = None,
        refresh_buttons_hook: Callable[[], None] | None = None,
    ) -> None:
        super().__init__("Photogrammétrie : Metashape", parent)
        self._session = session
        self._coordinator = coordinator
        self._dataset_name_provider = dataset_name_provider or (lambda: "")
        self._start_worker_fn = start_worker
        self._refresh_buttons_hook = refresh_buttons_hook
        self._executable: Path | None = None
        self._last_result: metashape_launcher.MetashapeResult | None = None
        # Suivi du projet Metashape ouvert par l'application : « Ouvrir un
        # projet existant » reste grisé tant que Metashape est ouvert dessus.
        self._project_psx: Path | None = None
        self._project_status_override: str | None = None
        self._import_log_path: Path | None = None
        self._open_timer = QTimer(self)
        self._open_timer.setInterval(2000)
        self._open_timer.timeout.connect(self._poll_metashape_project)
        self.hide()

        layout = QGridLayout(self)
        self.metashape_status_label = QLabel("Détection de Metashape…")
        self.metashape_status_label.setWordWrap(True)
        self.metashape_status_label.setStyleSheet("color: #9aa3b2;")
        layout.addWidget(self.metashape_status_label, 0, 0, 1, 2)
        self.metashape_project_label = QLabel("Projet : —")
        self.metashape_project_label.setWordWrap(True)
        self.metashape_project_label.setStyleSheet("color: #9aa3b2;")
        layout.addWidget(self.metashape_project_label, 1, 0, 1, 2)
        self.create_psx_button = accent(QPushButton("Créer et ouvrir dans Metashape"))
        self.create_psx_button.clicked.connect(self._metashape_create)
        self.open_psx_button = QPushButton("Ouvrir un projet existant")
        self.open_psx_button.clicked.connect(self._metashape_open)
        layout.addWidget(self.create_psx_button, 2, 0)
        layout.addWidget(self.open_psx_button, 2, 1)

        # Rangée d'activité locale à hauteur fixe (aucune « respiration » de la fenêtre).
        self.metashape_activity_row = QWidget(self)
        self.metashape_activity_row.setObjectName("metashapeActivityRow")
        self.metashape_activity_row.setStyleSheet(
            "QWidget#metashapeActivityRow { background: transparent; border: none; }"
        )
        self.metashape_activity_row.setFixedHeight(32)
        activity_layout = QHBoxLayout(self.metashape_activity_row)
        activity_layout.setContentsMargins(0, 0, 0, 0)
        self.metashape_activity_bar = QProgressBar()
        self.metashape_activity_bar.setRange(0, 0)
        self.metashape_activity_bar.setTextVisible(False)
        self.metashape_stage_label = QLabel("")
        self.metashape_stage_label.setStyleSheet("color: #9aa3b2;")
        activity_layout.addWidget(self.metashape_activity_bar, 2)
        activity_layout.addWidget(self.metashape_stage_label, 3)
        self.metashape_activity_bar.hide()
        self.metashape_stage_label.hide()
        layout.addWidget(self.metashape_activity_row, 3, 0, 1, 2)
        # Alias symétriques des widgets de progression EXIF (même contrat local).
        self.metashape_progress_row = self.metashape_activity_row
        self.metashape_progress_bar = self.metashape_activity_bar

        self.metashape_log_label = ClickableLabel("")
        self.metashape_log_label.setTextFormat(Qt.PlainText)
        self.metashape_log_label.setStyleSheet("color: #8ab4ff; background: transparent;")
        self.metashape_log_label.setCursor(Qt.PointingHandCursor)
        self.metashape_log_label.clicked.connect(self._open_import_log)
        self.metashape_log_label.hide()
        layout.addWidget(self.metashape_log_label, 4, 0, 1, 2)

        self.metashape_alert_label = QLabel("")
        self.metashape_alert_label.setObjectName("metashapeAlert")
        self.metashape_alert_label.setWordWrap(True)
        self.metashape_alert_label.setStyleSheet(
            "color: #fbbf24; background: #3a2c14; border: 1px solid #6b4e16;"
            " border-radius: 8px; padding: 6px;"
        )
        self.metashape_alert_label.hide()
        layout.addWidget(self.metashape_alert_label, 5, 0, 1, 2)

    def set_dataset_name_provider(self, provider: Callable[[], str]) -> None:
        """Injecte le fournisseur du nom saisi dans ``PreparationPanel`` (espace 3)."""
        self._dataset_name_provider = provider

    def apply_workflow_state(self, state: WorkflowUiState) -> None:
        """Affiche l'alerte contextuelle (analyse obsolète + noms conservés)."""
        if state.metashape_alert:
            self.metashape_alert_label.setText(state.metashape_alert)
            self.metashape_alert_label.show()
        else:
            self.metashape_alert_label.clear()
            self.metashape_alert_label.hide()

    def detect(self) -> None:
        """Détecte l'exécutable Metashape et met à jour le libellé d'état."""
        try:
            executable = metashape_launcher.find_metashape_executable(
                self._session.config
            )
        except MetashapeNotFoundError:
            self._executable = None
            self.metashape_status_label.setText(
                "Metashape n'est pas détecté sur cet appareil."
            )
            return
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Erreur lors de la détection de Metashape : %s", exc)
            self._executable = None
            self.metashape_status_label.setText(
                f"Erreur lors de la détection de Metashape : {exc}"
            )
            return
        self._executable = executable
        try:
            version = metashape_launcher.metashape_version(executable)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Version de Metashape illisible : %s", exc)
            version = None
        version_suffix = f", version {version}" if version else ""
        self.metashape_status_label.setText(
            f"Metashape est détecté sur cet appareil ({executable}{version_suffix})."
        )

    def stop_poll(self) -> None:
        """Arrête le timer de suivi du processus Metashape ouvert."""
        self._open_timer.stop()
        self._project_psx = None

    def reset(self) -> None:
        """Réinitialise le suivi et masque le panneau."""
        self.stop_poll()
        self._stop_activity()
        self._project_status_override = None
        self._set_import_log_link(None)
        self._set_project_label("Projet : —")
        self.metashape_alert_label.clear()
        self.metashape_alert_label.hide()
        self.hide()

    def _set_project_label(self, text: str) -> None:
        self.metashape_project_label.setText(text)

    def _start_activity(self, message: str) -> None:
        self.metashape_activity_bar.show()
        self.metashape_stage_label.setText(message)
        self.metashape_stage_label.show()

    def _stop_activity(self) -> None:
        self.metashape_activity_bar.hide()
        self.metashape_stage_label.clear()
        self.metashape_stage_label.hide()

    def _set_import_log_link(self, path: Path | None) -> None:
        self._import_log_path = Path(path) if path is not None else None
        if self._import_log_path is None:
            self.metashape_log_label.clear()
            self.metashape_log_label.setToolTip("")
            self.metashape_log_label.hide()
            return
        self.metashape_log_label.setText(
            "Ouvrir le journal d'import : " + str(self._import_log_path)
        )
        self.metashape_log_label.setToolTip(
            "Cliquer pour ouvrir " + metashape_launcher.IMPORT_LOG_NAME
        )
        self.metashape_log_label.show()

    def _open_import_log(self) -> None:
        path = self._import_log_path
        if path is None:
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.status_message.emit(
                "Impossible d'ouvrir le journal d'import Metashape : " + str(path),
                None,
            )

    def _resolve_import_log_path(self) -> Path | None:
        report = self._session.report
        if report is None:
            return None
        prep_conf = self._session.config.get("preparation", {})
        raw = prep_conf.get("prep_dir", "_prep") if hasattr(prep_conf, "get") else "_prep"
        if not isinstance(raw, str) or not raw.strip():
            raw = "_prep"
        return (
            Path(report.source_path)
            / raw.strip()
            / metashape_launcher.IMPORT_LOG_NAME
        )

    def _update_project_status_label(
        self,
        psx: Path | None,
        exploitable: bool,
        project_open: bool,
    ) -> None:
        if self._project_status_override == "partial":
            suffix = f" — {psx.name}" if psx is not None else ""
            self._set_project_label("Projet : import partiel" + suffix)
            return
        if self._project_status_override == "failed":
            self._set_project_label("Projet : échec de la dernière opération Metashape")
            return
        if psx is not None and psx.exists():
            if project_open:
                self._set_project_label(f"Projet : ouvert — {psx.name}")
            else:
                self._set_project_label(f"Projet : prêt — {psx.name}")
            return
        if exploitable and psx is not None:
            self._set_project_label(f"Projet : prêt à créer — {psx.name}")
            return
        self._set_project_label(
            "Projet : absent. Déplacez d'abord les rejets et, si nécessaire, "
            "renommez les photographies dans le panneau ci-dessus pour créer "
            "le projet Metashape."
        )

    def _dataset_name(self, source: Path) -> str:
        return (
            metashape_launcher.load_dataset_name(source, self._session.config)
            or self._dataset_name_provider().strip()
            or "dataset"
        )

    def _lock_metashape_buttons(self, tooltip: str) -> None:
        """Désactive les deux boutons avec leur raison, sans toucher au suivi."""
        self.create_psx_button.setEnabled(False)
        self.open_psx_button.setEnabled(False)
        self.create_psx_button.setToolTip(tooltip)
        self.open_psx_button.setToolTip(tooltip)

    def _disable_metashape_buttons(self, tooltip: str) -> None:
        self._lock_metashape_buttons(tooltip)
        self._project_psx = None
        self._open_timer.stop()

    def refresh_buttons(self, busy_task: WorkerTask | None = None) -> None:
        """Actualise l'activation, les infobulles et l'état du projet Metashape."""
        if self._session.report is None:
            self._set_project_label("Projet : absent")
            self._lock_metashape_buttons(
                "Aucune analyse disponible : lancez d'abord une analyse."
            )
            return
        task = busy_task if busy_task is not None else self._coordinator.active_task
        busy = task is not WorkerTask.IDLE or self._coordinator.is_busy
        if busy:
            if task is WorkerTask.METASHAPE:
                tooltip = "Opération Metashape en cours : attendez sa fin."
            else:
                tooltip = (
                    "Une opération est en cours : attendez sa fin avant de lancer Metashape."
                )
            self._lock_metashape_buttons(tooltip)
            return
        source = Path(self._session.report.source_path)
        try:
            name = self._dataset_name(source)
            psx = metashape_launcher.find_project(source, name)
            exploitable = metashape_launcher.has_exploitable_preparation(
                source, self._session.config
            )
        except PreparationRefusedError as exc:
            self._set_project_label("Projet : préparation illisible")
            self._disable_metashape_buttons(f"Préparation illisible : {exc}")
            return
        except ValueError:
            self._set_project_label("Projet : nom invalide")
            self._disable_metashape_buttons(
                "Nom de projet Metashape invalide : corrigez le nom du dataset "
                "avant de créer ou d'ouvrir un projet."
            )
            return
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception(
                "Erreur lors de l'actualisation des boutons Metashape : %s", exc
            )
            self._set_project_label("Projet : erreur d'actualisation")
            self._disable_metashape_buttons(
                f"Erreur lors de l'actualisation des boutons Metashape : {exc}"
            )
            return
        if self._executable is None:
            project_open = False
            if psx.exists():
                try:
                    project_open = metashape_launcher.is_project_open(psx)
                except Exception:  # noqa: BLE001
                    project_open = False
            self._update_project_status_label(psx, exploitable, project_open)
            self._lock_metashape_buttons(
                "Metashape n'est pas détecté sur cet appareil : installez-le ou "
                "renseignez son chemin dans Paramètres…."
            )
            return
        try:
            self.create_psx_button.setEnabled(
                self._executable is not None and not psx.exists() and exploitable
            )
            if self._executable is not None and psx.exists():
                self.create_psx_button.setToolTip(
                    "Un projet existe déjà. Utilisez « Ouvrir un projet existant », ou renommez "
                    "ou déplacez le fichier .psx."
                )
            elif not exploitable:
                self.create_psx_button.setToolTip(
                    "Déplacez d'abord les rejets et, si nécessaire, renommez les "
                    "photographies dans le panneau ci-dessus avant de créer le "
                    "projet Metashape."
                )
            else:
                self.create_psx_button.setToolTip("")
            project_open = metashape_launcher.is_project_open(psx)
            self._update_project_status_label(psx, exploitable, project_open)
            self._project_psx = psx if project_open else None
            if project_open:
                self._open_timer.start()
            else:
                self._open_timer.stop()
            self.open_psx_button.setEnabled(
                self._executable is not None and psx.exists() and not project_open
            )
            if project_open:
                open_tooltip = (
                    "Metashape est déjà ouvert sur ce projet : fermez-le pour pouvoir le rouvrir."
                )
            elif not psx.exists() and exploitable:
                open_tooltip = (
                    "Aucun projet Metashape (.psx) existant : créez-le d'abord avec "
                    "« Créer et ouvrir dans Metashape »."
                )
            elif not psx.exists():
                open_tooltip = (
                    "Aucun projet Metashape (.psx) existant : déplacez d'abord les "
                    "rejets et, si nécessaire, renommez les photographies dans le "
                    "panneau ci-dessus, puis créez le projet avec « Créer et ouvrir "
                    "dans Metashape »."
                )
            else:
                open_tooltip = ""
            self.open_psx_button.setToolTip(open_tooltip)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception(
                "Erreur lors de l'actualisation des boutons Metashape : %s", exc
            )
            self._set_project_label("Projet : erreur d'actualisation")
            self._disable_metashape_buttons(
                f"Erreur lors de l'actualisation des boutons Metashape : {exc}"
            )

    def open_project_direct(self, psx_path: Path) -> bool:
        """Ouvre un projet ``.psx`` détecté depuis l'écran Source, sans rapport requis.

        Ne renseigne jamais ``session.report`` : le worker ``MetashapeWorker("open")``
        reçoit explicitement le chemin du projet. Retourne ``True`` si le worker a
        été lancé, ``False`` sinon (un message est émis dans tous les cas d'échec).
        """
        if self._coordinator.is_busy or self._coordinator.is_thread_running():
            self.status_message.emit(
                "Une opération est en cours : attendez sa fin avant d'ouvrir Metashape.",
                None,
            )
            return False
        if self._executable is None:
            self.status_message.emit(
                "Metashape n'est pas détecté sur cet appareil : installez-le ou "
                "renseignez son chemin dans Paramètres….",
                None,
            )
            return False
        psx = Path(psx_path)
        if psx.suffix.lower() != ".psx":
            self.status_message.emit(
                f"Projet Metashape invalide (extension .psx attendue) : {psx}",
                None,
            )
            return False
        try:
            worker = MetashapeWorker(
                "open",
                psx.parent,
                self._session.config,
                self._executable,
                psx_path=psx,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Impossible d'ouvrir le projet Metashape : %s", exc)
            self.status_message.emit(
                f"Impossible d'ouvrir le projet Metashape : {exc}", None
            )
            return False
        self._set_metashape_running(True, "Ouverture de Metashape…")
        if self._start_metashape_worker(worker) is False:
            self._set_metashape_running(False)
            self._invoke_refresh_buttons()
            self.status_message.emit(
                "Impossible de démarrer Metashape : une opération est encore active.",
                None,
            )
            return False
        return True

    def _poll_metashape_project(self) -> None:
        """Réactive « Ouvrir un projet existant » quand Metashape se referme.

        Appelé toutes les 2 s ; ne consulte que le processus lancé.
        """
        psx = self._project_psx
        try:
            still_open = psx is not None and metashape_launcher.is_project_open(psx)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Erreur lors du suivi du projet Metashape : %s", exc)
            self.stop_poll()
            self._disable_metashape_buttons(
                f"Erreur lors du suivi du projet Metashape : {exc}"
            )
            return
        if not still_open:
            self.stop_poll()
            self._invoke_refresh_buttons()

    def _invoke_refresh_buttons(self) -> None:
        if self._refresh_buttons_hook is not None:
            self._refresh_buttons_hook()
        else:
            # Tâche explicite : ``finish()`` a déjà remis active_task à IDLE mais
            # le thread peut encore s'arrêter brièvement (``is_busy`` resterait vrai).
            self.refresh_buttons(busy_task=self._coordinator.active_task)

    def _start_metashape_worker(self, worker) -> bool:
        self._last_result = None
        extra_slots: dict[str, object] = {
            "metashape_progress": self._on_metashape_progress,
        }
        if hasattr(worker, "metashape_result"):
            extra_slots["metashape_result"] = self._on_metashape_result
        if self._start_worker_fn is not None:
            return self._start_worker_fn(
                worker,
                finished_slot=self._metashape_finished,
                extra_slots=extra_slots,
            )
        return self._coordinator.start(
            WorkerTask.METASHAPE,
            worker,
            self._metashape_finished,
            slots=extra_slots,
        )

    def _metashape_create(self) -> None:
        if (
            self._session.report is None
            or self._executable is None
            or self._coordinator.is_busy
        ):
            return
        source = Path(self._session.report.source_path)
        try:
            name = self._dataset_name(source)
            worker = MetashapeWorker(
                "create", source, self._session.config, self._executable, name
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Impossible de préparer la création Metashape : %s", exc)
            QMessageBox.warning(self, "Metashape", str(exc))
            return
        self._set_metashape_running(True, "Création du projet Metashape en cours…")
        if self._start_metashape_worker(worker) is False:
            self._set_metashape_running(False)
            self._invoke_refresh_buttons()
            self.status_message.emit(
                "Impossible de démarrer Metashape : une opération est encore active.",
                None,
            )

    def _metashape_open(self) -> None:
        if (
            self._session.report is None
            or self._executable is None
            or self._coordinator.is_busy
        ):
            return
        source = Path(self._session.report.source_path)
        try:
            name = self._dataset_name(source)
            worker = MetashapeWorker(
                "open", source, self._session.config, self._executable, name
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Impossible de préparer l'ouverture Metashape : %s", exc)
            QMessageBox.warning(self, "Metashape", str(exc))
            return
        self._set_metashape_running(True, "Ouverture de Metashape…")
        if self._start_metashape_worker(worker) is False:
            self._set_metashape_running(False)
            self._invoke_refresh_buttons()
            self.status_message.emit(
                "Impossible de démarrer Metashape : une opération est encore active.",
                None,
            )

    def _set_metashape_running(self, running: bool, message: str = "") -> None:
        self.create_psx_button.setEnabled(not running)
        self.open_psx_button.setEnabled(not running)
        if running:
            self._project_status_override = None
            self._set_import_log_link(None)
            self._set_project_label("Projet : opération en cours…")
            self._start_activity(message or "Opération Metashape en cours…")
        else:
            self._stop_activity()
        if message:
            self.status_message.emit(message, None)

    def _on_metashape_progress(self, label: str) -> None:
        if label:
            self.metashape_stage_label.setText(label)
        self.progress_text.emit(label)

    def _on_metashape_result(self, result: object) -> None:
        if isinstance(result, metashape_launcher.MetashapeResult):
            self._last_result = result

    @staticmethod
    def _format_metashape_partial_warning(
        result: metashape_launcher.MetashapeResult,
    ) -> str:
        opened = result.imported_count
        requested = result.requested_count
        if opened is not None and requested is not None:
            unimported = max(0, requested - opened)
            lines = [
                "Le projet Metashape a été créé, mais certains fichiers n'ont pas "
                "pu être importés :",
                "",
                f"• Fichiers ouverts : {opened} / {requested}",
                f"• Fichiers non importés : {unimported}",
            ]
        else:
            lines = [result.message.splitlines()[0]]

        error_map = {
            str(ext): str(err)
            for ext, err in dict(result.errors_by_ext).items()
        }
        counts_map: dict[str, int] = {}
        for ext, raw_count in dict(result.ignored_counts_by_ext).items():
            try:
                count = int(raw_count)
            except (TypeError, ValueError):
                continue
            if count > 0:
                counts_map[str(ext)] = count

        unsupported_parts: list[str] = []
        error_parts: list[str] = []
        if counts_map or error_map:
            for ext, count in counts_map.items():
                if ext in error_map:
                    error_parts.append(f"{ext} : {count} ({error_map[ext]})")
                else:
                    unsupported_parts.append(f"{ext} : {count}")
            for ext, err in error_map.items():
                if ext not in counts_map:
                    error_parts.append(f"{ext} : erreur ({err})")
        else:
            formats = result.unsupported_formats
            if not formats and result.ignored_files:
                exts = sorted({
                    Path(name).suffix.lower() or "(sans extension)"
                    for name in result.ignored_files
                })
                formats = ", ".join(exts)
            for raw_part in formats.split(", "):
                part = raw_part.strip()
                if not part:
                    continue
                if " : erreur (" in part or (
                    " : " in part and part.endswith(")") and "(" in part
                ):
                    error_parts.append(part)
                else:
                    unsupported_parts.append(part)

        if unsupported_parts:
            lines.append("• Formats non supportés : " + ", ".join(unsupported_parts))
        if error_parts:
            lines.append("• Erreurs d'import : " + ", ".join(error_parts))
        if not unsupported_parts and not error_parts:
            lines.append("• Formats non supportés : non précisé (voir le journal)")

        if "l'ouverture graphique a échoué" in result.message:
            lines.extend(["", result.message.splitlines()[0]])
        for line in result.message.splitlines()[1:]:
            if line.startswith(
                ("Destinations écartées avant import :", "Détails consignés dans :")
            ):
                lines.extend(["", line])
        return "\n".join(lines)

    def _metashape_finished(self, success: bool, message: str) -> None:
        self._coordinator.finish(WorkerTask.METASHAPE)
        self._stop_activity()
        result = self._last_result
        self._last_result = None
        if not success:
            self._project_status_override = "failed"
        elif result is not None and result.has_warnings:
            self._project_status_override = "partial"
        else:
            self._project_status_override = None
        if self._coordinator.closing:
            return
        if (not success) or (result is not None and result.has_warnings):
            self._set_import_log_link(self._resolve_import_log_path())
        else:
            self._set_import_log_link(None)
        self.status_message.emit(message, message)
        if not success:
            QMessageBox.warning(self, "Metashape", message)
        elif result is not None and result.has_warnings:
            QMessageBox.warning(
                self,
                "Metashape — Import partiel",
                self._format_metashape_partial_warning(result),
            )
        self._invoke_refresh_buttons()