"""Configuration de la journalisation avec rotation de fichiers.

Fournit ``resolve_log_dir`` pour résoudre le dossier cible (avec repli
uniquement si une variable d'environnement reste non résolue) et
``setup_logging`` pour configurer le logger racine sur
``photogrammetry_analyser.log`` (UTF-8, avec rotation) ainsi qu'un
handler console optionnel sur ``sys.stderr`` au niveau ``WARNING``.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Mapping
from logging.handlers import RotatingFileHandler
from pathlib import Path

_LOG_FORMAT = "%(asctime)s %(levelname)-8s [%(name)s] %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_APP_DIR_NAME = "PhotogrammetryAnalyser"


def _parse_int(value: object, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float, str)):
        return int(value)
    return default


def resolve_log_dir(logging_config: Mapping[str, object]) -> Path:
    """Résout le dossier cible depuis la configuration ``logging``.

    Développe les variables de la clé ``"path"`` avec
    ``os.path.expandvars`` (une clé absente ou vide donne ``Path("")``,
    sans repli). Si ``%`` ou ``$`` subsiste après expansion, bascule
    vers ``LOCALAPPDATA/PhotogrammetryAnalyser/logs`` sous Windows
    lorsque ``LOCALAPPDATA`` est définie, sinon vers
    ``~/.local/state/PhotogrammetryAnalyser/logs``.

    Ne crée pas le dossier sur disque.
    """
    raw_path = str(logging_config.get("path", ""))
    expanded = os.path.expandvars(raw_path)
    if "%" in expanded or "$" in expanded:
        # Variable non résolue (ex. %LOCALAPPDATA% absent) : repli sûr.
        if sys.platform == "win32" and "LOCALAPPDATA" in os.environ:
            base = Path(os.environ["LOCALAPPDATA"])
        else:
            base = Path.home() / ".local" / "state"
        resolved = base / _APP_DIR_NAME / "logs"
        logging.getLogger(__name__).debug(
            "Chemin de journalisation %r non résoluble, repli sur %s",
            raw_path,
            resolved,
        )
        return resolved
    return Path(expanded)


def setup_logging(config: Mapping[str, object], console: bool = True) -> Path:
    """Initialise la journalisation (fichier rotatif et console).

    Lit la section ``"logging"`` de ``config`` (``"path"``, ``"level"``
    par défaut ``"INFO"``, ``"rotation_mb"`` par défaut ``10``,
    ``"keep_files"`` par défaut ``5``), crée le dossier cible si
    nécessaire et configure le logger racine au niveau demandé.

    Installe un ``RotatingFileHandler`` UTF-8 sur
    ``photogrammetry_analyser.log`` et, si ``console`` est vrai, un
    ``StreamHandler(sys.stderr)`` fixé à ``WARNING``. Retourne le
    dossier effectif des journaux.

    La fonction est idempotente : les handlers précédemment installés
    par l'application sont retirés et fermés avant réinstallation.
    """
    raw_logging_cfg = config.get("logging", {})
    logging_cfg: Mapping[str, object] = (
        raw_logging_cfg if isinstance(raw_logging_cfg, Mapping) else {}
    )

    level_name = str(logging_cfg.get("level", "INFO"))
    level = getattr(logging, level_name.upper(), logging.INFO)
    rotation_mb = _parse_int(logging_cfg.get("rotation_mb", 10), 10)
    raw_keep_files = _parse_int(logging_cfg.get("keep_files", 5), 5)
    keep_files = max(1, raw_keep_files)
    if raw_keep_files < 1:
        logging.getLogger(__name__).warning(
            "logging.keep_files=%d ramené à 1 pour conserver la rotation des journaux.",
            raw_keep_files,
        )

    log_dir = resolve_log_dir(logging_cfg)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "photogrammetry_analyser.log"

    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_pdfa_managed", False):
            root.removeHandler(handler)
            handler.close()

    formatter = logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT)

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=rotation_mb * 1024 * 1024,
        backupCount=keep_files,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    file_handler._pdfa_managed = True  # type: ignore[attr-defined]
    root.addHandler(file_handler)

    if console:
        console_handler = logging.StreamHandler(sys.stderr)
        console_handler.setLevel(logging.WARNING)
        console_handler.setFormatter(formatter)
        console_handler._pdfa_managed = True  # type: ignore[attr-defined]
        root.addHandler(console_handler)

    root.setLevel(level)
    return log_dir