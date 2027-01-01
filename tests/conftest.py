"""Configuration et fixtures partagées pour la suite de tests.

- Positionne ``QT_QPA_PLATFORM=offscreen`` et la racine du dépôt dans
  ``sys.path`` avant tout import applicatif ou PySide6.
- Isole automatiquement les états globaux mutés par le code applicatif
  (journalisation, ``PIL.Image.MAX_IMAGE_PIXELS``, ``LOAD_TRUNCATED_IMAGES``,
  capture warnings ``image_reader``, registres ``metashape_launcher``).
- Protège ``config/settings.json`` uniquement dans les tests qui demandent la
  fixture opt-in ``isolated_settings_path`` (pas de protection automatique).
- Fournit des fixtures opt-in pour créer de vrais fichiers image sur disque,
  simuler ExifTool (lots + ``-stay_open``) et instancier ``MainWindow`` sans
  modale bloquante ni fuite de timers/threads.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any, Self, cast

import pytest

# Positionné avant tout import de PySide6 : le contrat de test impose l'offscreen
# même si une valeur incompatible (``windows``, ``minimal``) est déjà présente.
os.environ["QT_QPA_PLATFORM"] = "offscreen"

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

_CONTROL_ARG_RE = re.compile(r"^-(?:execute\d*|stay_open(?:=.*)?)$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Isolation automatique des états globaux (sans import lourd inutile)
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate_global_state():
    """Restaure les états globaux éventuellement modifiés pendant un test."""
    root_logger = logging.getLogger()
    previous_log_level = root_logger.level

    pil_image_mod = sys.modules.get("PIL.Image")
    pil_imagefile_mod = sys.modules.get("PIL.ImageFile")
    sentinel = object()
    previous_max_pixels = (
        getattr(pil_image_mod, "MAX_IMAGE_PIXELS", sentinel)
        if pil_image_mod is not None
        else sentinel
    )
    previous_load_truncated = (
        getattr(pil_imagefile_mod, "LOAD_TRUNCATED_IMAGES", sentinel)
        if pil_imagefile_mod is not None
        else sentinel
    )

    yield

    # 1. Handlers de journalisation (évite les verrous Windows sur tmp_path).
    for handler in list(root_logger.handlers):
        if getattr(handler, "_pdfa_managed", False):
            root_logger.removeHandler(handler)
            try:
                handler.close()
            except OSError:
                pass
    root_logger.setLevel(previous_log_level)

    # 2. Limites et options globales Pillow (modifiées par configure_pillow_limits).
    pil_image_mod = sys.modules.get("PIL.Image")
    if pil_image_mod is not None:
        if previous_max_pixels is not sentinel:
            cast(Any, pil_image_mod).MAX_IMAGE_PIXELS = previous_max_pixels
        else:
            # Premier import pendant le test : restaure la valeur par défaut Pillow.
            cast(Any, pil_image_mod).MAX_IMAGE_PIXELS = (1024 * 1024 * 1024 // 4) // 3

    pil_imagefile_mod = sys.modules.get("PIL.ImageFile")
    if pil_imagefile_mod is not None:
        if previous_load_truncated is not sentinel:
            cast(Any, pil_imagefile_mod).LOAD_TRUNCATED_IMAGES = previous_load_truncated
        else:
            cast(Any, pil_imagefile_mod).LOAD_TRUNCATED_IMAGES = False

    # 3. État de capture warnings par thread dans readers.image_reader.
    image_reader_mod = sys.modules.get("readers.image_reader")
    if image_reader_mod is not None:
        with image_reader_mod._WARN_LOCK:
            image_reader_mod._WARN_BY_THREAD.clear()
            if image_reader_mod._WARN_REFCOUNT == 0:
                cast(Any, image_reader_mod)._WARN_SAVED = None

    # 4. Registres de processus Metashape.
    launcher = sys.modules.get("services.metashape_launcher")
    if launcher is not None:
        with launcher._LAUNCHED_LOCK:
            launcher._LAUNCHED.clear()
            launcher._PENDING_LAUNCHES.clear()
        with launcher._CREATION_LOCKS_GUARD:
            launcher._CREATION_LOCKS.clear()

    # 5. Cache de pré-calcul de fin d'analyse (faible-référencé, vidé par propreté).
    precompute_mod = sys.modules.get("gui.report_precompute")
    if precompute_mod is not None:
        precompute_mod.clear_precompute_cache()


# ---------------------------------------------------------------------------
# Configuration et fichiers synthétiques sur disque
# ---------------------------------------------------------------------------


@pytest.fixture
def default_cfg() -> dict[str, Any]:
    """Copie profonde modifiable de la configuration par défaut."""
    from config.defaults import default_config

    return default_config()


@pytest.fixture
def frozen_cfg(default_cfg: dict[str, Any]) -> Mapping[str, Any]:
    """Vue gelée en profondeur de la configuration par défaut."""
    from core.immutable import deep_freeze

    return deep_freeze(default_cfg)


@pytest.fixture
def isolated_settings_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Redirige ``settings_path()`` vers un fichier temporaire isolé."""
    import config as cfg_pkg
    import config.loader as cfg_loader

    target = tmp_path / "settings.json"
    monkeypatch.setattr(cfg_loader, "settings_path", lambda: target)
    monkeypatch.setattr(cfg_pkg, "settings_path", lambda: target)
    return target


@pytest.fixture
def dataset_dir(tmp_path: Path) -> Path:
    """Dossier source vide pour un dataset synthétique."""
    folder = tmp_path / "dataset"
    folder.mkdir()
    return folder


@pytest.fixture
def make_jpeg(dataset_dir: Path) -> Callable[..., Path]:
    """Fabrique de vrais fichiers image valides dans ``dataset_dir`` (ou cible)."""

    def _create(
        name: str = "photo_01.jpg",
        *,
        size: tuple[int, int] = (64, 48),
        color: tuple[int, int, int] = (120, 140, 160),
        folder: Path | None = None,
        fmt: str = "JPEG",
        exif_bytes: bytes | None = None,
        exif_tags: Mapping[int, Any] | None = None,
        icc_profile: bytes | None = None,
    ) -> Path:
        from PIL import Image

        target_dir = folder if folder is not None else dataset_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / name
        image = Image.new("RGB", size, color)
        save_kwargs: dict[str, Any] = {}
        if exif_bytes is not None:
            save_kwargs["exif"] = exif_bytes
        elif exif_tags is not None:
            exif = Image.Exif()
            for tag_id, value in exif_tags.items():
                exif[tag_id] = value
            save_kwargs["exif"] = exif.tobytes()
        if icc_profile is not None:
            save_kwargs["icc_profile"] = icc_profile
        image.save(path, format=fmt, **save_kwargs)
        return path

    return _create


@pytest.fixture
def make_corrupt_file(dataset_dir: Path) -> Callable[..., Path]:
    """Fabrique de fichiers invalides/tronqués sur disque."""

    def _create(
        name: str = "corrupt.jpg",
        *,
        content: bytes = b"not-a-valid-image",
        folder: Path | None = None,
    ) -> Path:
        target_dir = folder if folder is not None else dataset_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / name
        path.write_bytes(content)
        return path

    return _create


# ---------------------------------------------------------------------------
# Doubles ExifTool (lots + -stay_open) et accès opt-in au binaire embarqué
# ---------------------------------------------------------------------------


@dataclass
class FakeStayOpenProcess:
    """Double léger de ``StayOpenExifTool`` pour tester l'écriture ``-stay_open``."""

    handler: Callable[[list[str]], Any] | None = None
    responses: Sequence[Any] = ()
    default_output: str = "    1 image files updated"
    default_stderr: str = ""
    commands: list[list[str]] = field(default_factory=list)
    _running: bool = False
    _json_client: Any = field(default=None, repr=False)
    _queue: deque[Any] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._queue = deque(self.responses)

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc_val: BaseException | None,
        _exc_tb: TracebackType | None,
    ) -> None:
        self.stop()

    @property
    def is_running(self) -> bool:
        return self._running

    def start(self) -> None:
        self._running = True

    def stop(self) -> None:
        self._running = False

    def execute(
        self,
        args: Sequence[str],
        cancel_check: Callable[[], bool] | None = None,
    ) -> Any:
        from core.exceptions import ExifToolError
        from readers.exiftool_client import StayOpenResult

        if not self._running:
            raise ExifToolError("Le processus ExifTool -stay_open n'est pas démarré.")

        cmd: list[str] = []
        for arg in args:
            if not isinstance(arg, str):
                raise ExifToolError(f"Argument ExifTool non textuel : {arg!r}")
            if "\n" in arg or "\r" in arg or "\x00" in arg:
                raise ExifToolError(f"Argument ExifTool contenant un caractère interdit : {arg!r}")
            if _CONTROL_ARG_RE.match(arg.strip()):
                raise ExifToolError(f"Directive de contrôle interdite dans execute() : {arg!r}")
            cmd.append(arg)

        self.commands.append(cmd)
        if cancel_check is not None:
            cancel_check()

        if self._json_client is not None and "-json" in cmd:
            import json

            tail = cmd[cmd.index("-n") + 1 :] if "-n" in cmd else cmd[3:]
            extra_args = tuple(a for a in tail if a.startswith("-"))
            path_strs = [a for a in tail if not a.startswith("-")]
            paths = [Path(p) for p in path_strs]
            try:
                payload = self._json_client.read_json_batch(paths, extra_args=extra_args)
            except BaseException:
                self._running = False
                raise
            return StayOpenResult(output=json.dumps(payload), stderr="")

        outcome: Any
        if self.handler is not None:
            outcome = self.handler(cmd)
        elif self._queue:
            outcome = self._queue.popleft()
        else:
            outcome = StayOpenResult(output=self.default_output, stderr=self.default_stderr)

        if isinstance(outcome, BaseException):
            self._running = False
            raise outcome
        if isinstance(outcome, StayOpenResult):
            return outcome
        if isinstance(outcome, tuple) and len(outcome) == 2:
            return StayOpenResult(output=str(outcome[0]), stderr=str(outcome[1]))
        if isinstance(outcome, str):
            return StayOpenResult(output=outcome, stderr=self.default_stderr)
        return StayOpenResult(output=self.default_output, stderr=self.default_stderr)


@dataclass
class FakeExifToolClient:
    """Double léger de ``ExifToolClient`` pour tests sans sous-processus."""

    available: bool = True
    version: str | None = "12.76"
    batch_size: int = 200
    timeout_seconds: float = 120.0
    write_timeout_seconds: float = 60.0
    metadata_by_name: dict[str, dict[str, Any]] = field(default_factory=dict)
    omit_files: set[str] = field(default_factory=set)
    read_handler: Callable[[list[Path], tuple[str, ...]], list[dict[str, Any]]] | None = None
    read_calls: list[tuple[list[Path], tuple[str, ...]]] = field(default_factory=list)
    write_batch_calls: list[list[list[str]]] = field(default_factory=list)
    stay_open_factory: Callable[[], Any] | None = None
    stay_open_sessions: list[Any] = field(default_factory=list)

    def read_json_batch(
        self, paths: Sequence[Path], extra_args: Sequence[str] = ()
    ) -> list[dict[str, Any]]:
        path_list = [Path(p) for p in paths]
        args_tuple = tuple(extra_args)
        self.read_calls.append((path_list, args_tuple))
        if not path_list:
            return []
        if not self.available:
            from core.exceptions import ExifToolError

            raise ExifToolError("ExifTool indisponible (fake).")
        if self.read_handler is not None:
            return self.read_handler(path_list, args_tuple)
        results: list[dict[str, Any]] = []
        for path in path_list:
            if path.name in self.omit_files:
                continue
            payload = dict(self.metadata_by_name.get(path.name, {}))
            payload.setdefault("SourceFile", str(path))
            results.append(payload)
        return results

    def stay_open(self, timeout_seconds: float | None = None) -> Any:
        del timeout_seconds
        if not self.available:
            from core.exceptions import ExifToolError

            raise ExifToolError("ExifTool indisponible (fake).")
        if self.stay_open_factory is not None:
            session = self.stay_open_factory()
            if isinstance(session, FakeStayOpenProcess) and session._json_client is None:
                session._json_client = self
        else:
            session = FakeStayOpenProcess(_json_client=self)
        self.stay_open_sessions.append(session)
        return session

    def run_write_batch(
        self, commands: Sequence[Sequence[str]]
    ) -> subprocess.CompletedProcess[str]:
        if not commands:
            return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        if not self.available:
            from core.exceptions import ExifToolError

            raise ExifToolError("ExifTool indisponible (fake).")
        self.write_batch_calls.append([list(cmd) for cmd in commands])
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")


@pytest.fixture
def fake_exiftool_client() -> FakeExifToolClient:
    """Retourne un client ExifTool factice configurable par test."""
    return FakeExifToolClient()


# ---------------------------------------------------------------------------
# Helpers Qt / GUI (chargés uniquement pour les tests GUI)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def qt_app():
    """Instance unique de ``QApplication`` en mode offscreen."""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@dataclass
class ModalDialogController:
    """Contrôleur de modales neutralisées : enregistre et simule les réponses."""

    recorded: list[tuple[str, str, str]] = field(default_factory=list)
    question_result: Any = None
    information_result: Any = None
    warning_result: Any = None
    critical_result: Any = None
    exec_result: Any = None
    directory_result: str = ""
    save_file_result: tuple[str, str] = ("", "")
    open_file_result: tuple[str, str] = ("", "")
    input_text_result: tuple[str, bool] = ("", False)


@pytest.fixture
def modal_dialogs(monkeypatch: pytest.MonkeyPatch) -> ModalDialogController:
    """Neutralise toutes les boîtes modales Qt et permet de configurer leurs retours."""
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    import gui.exif_panel as exif_panel_mod

    controller = ModalDialogController(
        question_result=QMessageBox.No,
        information_result=QMessageBox.Ok,
        warning_result=QMessageBox.Ok,
        critical_result=QMessageBox.Ok,
        exec_result=QMessageBox.Ok,
    )

    def _record_msg(kind: str, attr_name: str):
        def _handler(_parent, title: str = "", text: str = "", *_args, **_kwargs):
            controller.recorded.append((kind, str(title), str(text)))
            return getattr(controller, attr_name)

        return _handler

    def _record_exec(box: QMessageBox):
        controller.recorded.append(
            ("QMessageBox.exec", str(box.windowTitle()), str(box.text()))
        )
        return controller.exec_result

    def _record_dialog(kind: str, attr_name: str):
        def _handler(_parent, title: str = "", *_args, **_kwargs):
            controller.recorded.append((kind, str(title), ""))
            return getattr(controller, attr_name)

        return _handler

    def _record_input(_parent, title: str = "", label: str = ""):
        controller.recorded.append(("QInputDialog", str(title), str(label)))
        return controller.input_text_result

    monkeypatch.setattr(QMessageBox, "information", _record_msg("QMessageBox.information", "information_result"))
    monkeypatch.setattr(QMessageBox, "warning", _record_msg("QMessageBox.warning", "warning_result"))
    monkeypatch.setattr(QMessageBox, "critical", _record_msg("QMessageBox.critical", "critical_result"))
    monkeypatch.setattr(QMessageBox, "question", _record_msg("QMessageBox.question", "question_result"))
    monkeypatch.setattr(QMessageBox, "exec", _record_exec)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", _record_dialog("QFileDialog.dir", "directory_result"))
    monkeypatch.setattr(QFileDialog, "getSaveFileName", _record_dialog("QFileDialog.save", "save_file_result"))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", _record_dialog("QFileDialog.open", "open_file_result"))
    monkeypatch.setattr(exif_panel_mod, "QInputDialog_getText", _record_input)
    return controller


@pytest.fixture
def make_main_window(
    qt_app,
    monkeypatch: pytest.MonkeyPatch,
    default_cfg: dict[str, Any],
    isolated_settings_path: Path,
) -> Iterator[Callable[..., Any]]:
    """Fabrique de ``MainWindow`` avec isolation config, fermeture et nettoyage Qt garantis."""
    from PySide6.QtCore import QCoreApplication, QEvent

    from gui.main_window import MainWindow
    from gui.metashape_panel import MetashapePanel
    from readers.exiftool_client import ExifToolClient

    del isolated_settings_path  # garantit la redirection de config/settings.json
    created: list[MainWindow] = []

    def _create(
        config: Mapping[str, Any] | None = None,
        *,
        exiftool_client: Any = None,
        detect_metashape: bool = False,
    ) -> MainWindow:
        cfg = default_cfg if config is None else config
        if exiftool_client is not None:
            monkeypatch.setattr(
                ExifToolClient,
                "from_config",
                classmethod(lambda _cls, _c, _client=exiftool_client: _client),
            )
        if not detect_metashape:
            monkeypatch.setattr(MetashapePanel, "detect", lambda self: None)
        # La ligne « Cette machine » ne doit jamais lancer de thread ni de processus
        # réel dans les tests (son affichage et sa logique ont leurs tests dédiés).
        monkeypatch.setattr(
            MetashapePanel, "preload_machine_info", lambda self: None
        )
        monkeypatch.setattr(
            MetashapePanel,
            "refresh_machine_info",
            lambda self, **_kw: None,
        )
        window = MainWindow(cfg)
        created.append(window)
        return window

    yield _create

    for window in reversed(created):
        try:
            window.source_panel.stop_scan_timer()
            window.metashape_panel.stop_poll()
            window.coordinator.cleanup()
            window.close()
        finally:
            window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qt_app.processEvents()