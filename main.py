"""Point d'entrée de Photogrammetry Dataset Analyser.

Charge et valide la configuration, initialise la journalisation (rotation),
vérifie ExifTool (mode limité le cas échéant), puis démarre l'interface.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

# Le projet vit à la racine du dépôt : les packages (core, gui…) y résident.
PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import load_config  # noqa: E402
from core.logging_setup import setup_logging  # noqa: E402

_LOG_FORMAT = "%(asctime)s %(levelname)-8s [%(name)s] %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
_APP_ICON_PATH = PROJECT_ROOT / "resources" / "icon.svg"
_WINDOWS_APP_ID = "HocineDahmani.PhotogrammetryDatasetAnalyser"


def _configure_console_fallback() -> None:
    """Installe un handler console de secours si le fichier de logs échoue."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_pdfa_managed", False):
            root.removeHandler(handler)
            try:
                handler.close()
            except OSError:
                pass
    console = logging.StreamHandler(sys.stderr)
    console.setLevel(logging.WARNING)
    console.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT))
    console._pdfa_managed = True  # type: ignore[attr-defined]
    root.addHandler(console)
    root.setLevel(logging.WARNING)


def _configure_windows_app_id() -> None:
    """Distingue l'icône de l'application de celle de Python dans la barre des tâches."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            _WINDOWS_APP_ID
        )
    except (AttributeError, OSError):
        pass


def main() -> int:
    """Démarre l'application."""
    try:
        config = load_config()
    except Exception as exc:  # noqa: BLE001 — configuration indispensable
        print(f"Configuration invalide : {exc}", file=sys.stderr)
        return 2
    LOGGER = logging.getLogger(__name__)
    try:
        log_dir = setup_logging(config)
    except OSError as exc:
        _configure_console_fallback()
        LOGGER.warning(
            "Journalisation sur fichier indisponible (%s) : repli console.", exc
        )
    else:
        LOGGER.info(
            "Démarrage de Photogrammetry Dataset Analyser — journaux : %s", log_dir
        )

    _configure_windows_app_id()
    app = QApplication(sys.argv)
    app.setApplicationName("Photogrammetry Dataset Analyser")
    if _APP_ICON_PATH.is_file():
        app_icon = QIcon(str(_APP_ICON_PATH))
        if not app_icon.isNull():
            app.setWindowIcon(app_icon)

    from gui.main_window import MainWindow
    from readers.exiftool_client import ExifToolClient

    exiftool = ExifToolClient.from_config(config)
    if not exiftool.available:
        LOGGER.warning("ExifTool indisponible : mode limité")

    window = MainWindow(config, exiftool_client=exiftool)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())