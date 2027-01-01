"""Détection et lancement de Metashape.

- Détection : un chemin explicite valide (configuration, puis
  ``METASHAPE_PATH``) est retenu tel quel ; sinon, parmi les
  installations du registre Windows et des chemins standards, la
  version la plus récente l'emporte (une ancienne 1.x ne prime pas).
- Version : ressources du ``.exe`` (``ctypes``, Windows seulement) ;
  une valeur factice (``1.0.0.0``, ``1.0.0.1``) est remplacée par
  ``DisplayVersion`` des clés ``Uninstall``. Édition : plusieurs indices
  (nom de produit, dossier, clé de registre) ; en cas de doute elle est
  « inconnue », et seule l'édition Standard bloque la création.
- Création du projet : ``images.txt`` et un script d'import écrits dans
  le dossier de préparation, exécutés en headless
  (``metashape.exe -r <script>``, ``PYTHONIOENCODING=utf-8``, résumé JSON
  ASCII, timeout puis arrêt forcé) ; les caméras réellement importées sont
  contrôlées et un journal horodaté est tenu en ajout. Import complet sans
  avertissement : fichiers transitoires supprimés ; sinon conservés pour diagnostic.
- Sécurité : validation stricte du nom de projet et confinement dans le
  dossier source, avec ``lstat`` de chaque segment pour refuser liens et
  reparse points ; refus de création si une instance tourne
  (``%SystemRoot%\\System32\\tasklist.exe``, code retour contrôlé, refus
  également si le contrôle est impossible) ; nettoyage après arrêt confirmé,
  avec identité des artefacts revérifiée et conservation de tout objet
  préexistant, substitué ou à l'état post-sauvegarde incertain. Les accès
  Windows sont remplaçables en test.
"""

from __future__ import annotations

import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, cast

from core.exceptions import MetashapeNotFoundError, PreparationRefusedError
from core.models import is_operation_usable_for_metashape
from core.paths import extended_path, validate_dataset_name
from readers.file_fingerprint import (
    FINGERPRINT_ALGORITHM,
    compute_integrity_fingerprint,
    compute_sha256_full,
)
from services.dataset_preparer import (
    MAPPING_FILENAME,
    PLAN_FILENAME,
    PLAN_SCHEMA_VERSION,
    read_mapping_rows,
)
from services.file_operations import safe_dataset_path

if sys.platform == "win32":  # pragma: no cover - Windows uniquement
    import winreg
else:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

LOGGER = logging.getLogger(__name__)

#: Attente (s) après ``terminate`` puis ``kill``, et pour drainer la
#: sortie d'un processus déjà terminé.
KILL_GRACE_SECONDS = 10.0

#: Variable d'environnement donnant un chemin explicite (dossier ou
#: ``metashape.exe``), après celui de la configuration.
METASHAPE_PATH_ENV = "METASHAPE_PATH"

#: Clés de registre Windows (ruche, clé) portant ``InstallDir``, dans
#: l'ordre de recherche.
_REGISTRY_KEYS: tuple[tuple[str, str], ...] = (
    ("HKEY_LOCAL_MACHINE", r"SOFTWARE\Agisoft\Metashape Pro"),
    ("HKEY_LOCAL_MACHINE", r"SOFTWARE\WOW6432Node\Agisoft\Metashape Pro"),
    ("HKEY_CURRENT_USER", r"SOFTWARE\Agisoft\Metashape Pro"),
    ("HKEY_LOCAL_MACHINE", r"SOFTWARE\Agisoft\Metashape"),
)

#: Chemins standards de ``metashape.exe``, essayés après le registre.
_STANDARD_PATHS: tuple[str, ...] = (
    r"C:\Program Files\Agisoft\Metashape Pro\metashape.exe",
    r"C:\Program Files\Agisoft\Metashape\metashape.exe",
    r"C:\Program Files\Agisoft Metashape Pro\metashape.exe",
    r"C:\Program Files\Agisoft Metashape\metashape.exe",
)

_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_FORBIDDEN_FILENAME_CHARS: frozenset[str] = frozenset(r'\/:*?"<>|')
_PLAN_INTEGRITY_MODES: frozenset[str] = frozenset({"partial", "full"})
_PLAN_STATUS_CODES: frozenset[str] = frozenset({"Accepted", "Rejected", "Unreadable"})
_PLAN_PREFLIGHT_RESULTS: frozenset[str] = frozenset({
    "ready",
    "failed_io",
    "skipped_source_changed",
    "skipped_integrity_unavailable",
})
_UNSET = object()
_ORIGINAL_POPEN_COMMUNICATE = subprocess.Popen.communicate


# ---------------------------------------------------------------------------
# Utilitaires internes de configuration, chemins et conversions sûres.
# ---------------------------------------------------------------------------


def _section(config: Mapping[str, object] | None, name: str) -> Mapping[str, object]:
    """Retourne la sous-section ``name`` si c'est un mapping, sinon ``{}``."""
    if not isinstance(config, Mapping):
        return {}
    value = config.get(name)
    return value if isinstance(value, Mapping) else {}


def _abs_path(path: str | Path) -> Path:
    """Rend ``path`` absolu sans déréférencer les liens symboliques."""
    return Path(os.path.abspath(os.fspath(path)))


def _resolve_executable_arg(executable: Path) -> Path:
    """Résout un chemin d'exécutable relatif avant changement de ``cwd``."""
    exe = Path(executable)
    if exe.is_absolute():
        return exe
    if len(exe.parts) > 1 or exe.is_file():
        return _abs_path(exe)
    return exe


def _safe_int(value: object, default: int | None = None) -> int | None:
    """Convertit ``value`` en ``int`` en excluant ``bool`` et valeurs invalides.

    Retourne ``default`` pour ``None``, ``bool`` ou si ``int()`` lève
    ``TypeError``/``ValueError`` ; un flottant infini lève ``OverflowError``.
    """
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(cast(Any, value))
    except (TypeError, ValueError):
        return default


def _validate_dataset_name(dataset_name: str) -> str:
    """Valide un nom de dataset via le validateur partagé (nom de projet sûr)."""
    try:
        return validate_dataset_name(dataset_name)
    except ValueError as exc:
        raise ValueError(f"Nom de projet Metashape invalide : {dataset_name!r}") from exc


def _safe_project_paths(source: Path, dataset_name: str) -> tuple[Path, Path]:
    """Construit ``(psx_path, files_dir)`` confinés dans ``source``."""
    abs_source = _abs_path(source)
    resolved_source = abs_source.resolve()
    safe_name = _validate_dataset_name(dataset_name)
    psx_path = abs_source / f"{safe_name}.psx"
    files_dir = abs_source / f"{safe_name}.files"
    if (
        psx_path.resolve().parent != resolved_source
        or files_dir.resolve().parent != resolved_source
    ):
        raise ValueError(f"Chemin de projet hors du dossier source : {psx_path}")
    safe_dataset_path(abs_source, psx_path.name)
    safe_dataset_path(abs_source, files_dir.name)
    return psx_path, files_dir


def _is_safe_plan_relative_path(value: object) -> bool:
    """Vrai si ``value`` est un chemin relatif sûr du plan (imbrication permise)."""
    if not isinstance(value, str) or not value.strip():
        return False
    if any(ord(char) < 32 or char == ":" for char in value):
        return False
    normalized = value.replace("\\", "/")
    if normalized.startswith("/") or _WINDOWS_DRIVE_RE.match(normalized):
        return False
    parts = normalized.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    return all(
        part.split(".", 1)[0].rstrip().upper() not in _WINDOWS_RESERVED_NAMES
        for part in parts
    )


def _is_safe_root_filename(rel_path: str) -> bool:
    """Vrai si ``rel_path`` désigne uniquement un fichier direct à la racine."""
    if not isinstance(rel_path, str) or not rel_path or rel_path in (".", ".."):
        return False
    if (
        any(ord(ch) < 32 for ch in rel_path)
        or any(ch in _FORBIDDEN_FILENAME_CHARS for ch in rel_path)
        or rel_path.endswith((" ", "."))
        or _WINDOWS_DRIVE_RE.match(rel_path)
    ):
        return False
    return rel_path.split(".", 1)[0].rstrip().upper() not in _WINDOWS_RESERVED_NAMES


def _resolve_prep_dir(source: Path, config: Mapping[str, object] | None) -> Path:
    """Résout le dossier ``prep_dir`` en garantissant qu'il reste dans ``source``."""
    abs_source = _abs_path(source)
    resolved_source = abs_source.resolve()
    raw = _section(config, "preparation").get("prep_dir", "_prep")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"Répertoire de préparation invalide : {raw!r}")
    cleaned = raw.strip().rstrip("/\\")
    if not cleaned:
        raise ValueError(f"Répertoire de préparation invalide : {raw!r}")
    candidate = Path(cleaned)
    if candidate.is_absolute() or _WINDOWS_DRIVE_RE.match(cleaned):
        raise ValueError(f"prep_dir doit être relatif au dossier source : {raw!r}")
    parts = cleaned.replace("\\", "/").split("/")
    for part in parts:
        if (
            part in ("", ".", "..")
            or part != part.strip()
            or any(ord(ch) < 32 for ch in part)
            or any(ch in _FORBIDDEN_FILENAME_CHARS for ch in part)
            or part.endswith((" ", "."))
            or part.split(".", 1)[0].rstrip().upper() in _WINDOWS_RESERVED_NAMES
        ):
            raise ValueError(f"Segment prep_dir invalide : {raw!r}")
    prep_dir = abs_source / "/".join(parts)
    resolved_prep = safe_dataset_path(abs_source, "/".join(parts))
    if resolved_prep == resolved_source:
        raise ValueError(f"prep_dir hors du dossier source : {raw!r}")
    return prep_dir


# ---------------------------------------------------------------------------
# Accès Windows (registre, ressources du .exe) isolés pour les tests.
# ---------------------------------------------------------------------------


def _read_registry_install_dir(hive_name: str, key_path: str) -> str | None:
    """Valeur ``InstallDir`` d'une clé du registre.

    ``None`` si absente, vide, ou hors Windows ; l'existence du dossier
    n'est pas vérifiée.
    """
    if winreg is None or sys.platform != "win32":
        return None
    try:  # pragma: no cover - Windows uniquement
        hive = getattr(winreg, hive_name)
        with winreg.OpenKey(hive, key_path) as key:
            value, _kind = winreg.QueryValueEx(key, "InstallDir")
    except OSError:
        return None
    return str(value) if value else None


def _get_exe_version_string(path: Path, query: str = "FileVersion") -> str | None:
    """Chaîne des ressources du ``.exe`` (``query`` : ``FileVersion``…).

    ``None`` hors Windows, ou si la ressource est absente ou illisible.
    """
    if sys.platform != "win32":  # pragma: no cover - exécuté sous Windows seulement
        return None
    import ctypes
    from ctypes import wintypes

    try:  # pragma: no cover - Windows uniquement
        version_dll = ctypes.WinDLL("version")
        get_size = version_dll.GetFileVersionInfoSizeW
        get_size.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        get_size.restype = wintypes.DWORD

        get_info = version_dll.GetFileVersionInfoW
        get_info.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
        ]
        get_info.restype = wintypes.BOOL

        ver_query = version_dll.VerQueryValueW
        ver_query.argtypes = [
            wintypes.LPCVOID,
            wintypes.LPCWSTR,
            ctypes.POINTER(wintypes.LPVOID),
            ctypes.POINTER(wintypes.UINT),
        ]
        ver_query.restype = wintypes.BOOL

        exe_str = str(path)
        handle = wintypes.DWORD(0)
        size = get_size(exe_str, ctypes.byref(handle))
        if not size:
            return None
        data = ctypes.create_string_buffer(size)
        if not get_info(exe_str, 0, size, data):
            return None

        block = wintypes.LPVOID()
        length = wintypes.UINT(0)
        if not ver_query(
            data, "\\VarFileInfo\\Translation", ctypes.byref(block), ctypes.byref(length)
        ):
            return None
        if not block.value or length.value < 4:
            return None

        codepage = ctypes.cast(
            block, ctypes.POINTER(ctypes.c_uint16 * 2)
        ).contents
        subblock = f"\\StringFileInfo\\{codepage[0]:04x}{codepage[1]:04x}\\{query}"
        str_ptr = wintypes.LPVOID()
        str_len = wintypes.UINT(0)
        if not ver_query(
            data, subblock, ctypes.byref(str_ptr), ctypes.byref(str_len)
        ):
            return None
        if not str_ptr.value or str_len.value == 0:
            return None
        text = ctypes.wstring_at(str_ptr.value, str_len.value).rstrip("\x00")
        return text or None
    except Exception:  # noqa: BLE001 — diagnostic non bloquant
        return None


def _is_metashape_running() -> bool | None:
    """État Metashape : ``False`` hors Windows, ``None`` si contrôle impossible."""
    if sys.platform != "win32":
        LOGGER.debug("Détection tasklist indisponible hors Windows : considérée inactive")
        return False
    system_root = os.environ.get("SystemRoot")
    if not system_root:
        LOGGER.warning("SystemRoot absent : contrôle des processus Metashape impossible")
        return None
    tasklist = Path(system_root) / "System32" / "tasklist.exe"
    try:  # pragma: no cover - Windows uniquement
        result = subprocess.run(
            [str(tasklist), "/FI", "IMAGENAME eq metashape.exe"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=_creationflags_no_window(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        LOGGER.warning("Impossible de vérifier les processus Metashape via tasklist : %s", exc)
        return None
    if result.returncode != 0:
        stderr = result.stderr or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        LOGGER.warning(
            "Contrôle tasklist impossible (code %d) : %s",
            result.returncode,
            stderr.strip()[:300],
        )
        return None
    stdout = result.stdout or ""
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", errors="replace")
    return "metashape.exe" in stdout.lower()


#: Versions factices du ``.exe`` (Agisoft), ignorées.
_PLACEHOLDER_EXE_VERSIONS: frozenset[str] = frozenset({"1.0.0.1", "1.0.0.0"})


def _norm_win_path(value: str | Path) -> str:
    """Chemin absolu normalisé, variables d'environnement développées.

    La casse et les séparateurs ne sont normalisés que sous Windows.
    """
    cleaned = os.path.expandvars(str(value).strip().strip('"')).strip()
    return os.path.normcase(os.path.abspath(cleaned))


def _reg_query_str(key: object, name: str) -> str:
    """Valeur texte d'une clé ouverte, sans espaces de bord ; ``""`` sinon."""
    if winreg is None:
        return ""
    try:  # pragma: no cover - Windows uniquement
        value, _kind = winreg.QueryValueEx(key, name)  # type: ignore[arg-type]
    except OSError:
        return ""
    return str(value).strip() if value else ""


def _parse_display_icon_path(display_icon: str) -> str | None:
    """Extrait le chemin absolu d'une valeur registre ``DisplayIcon``."""
    stripped = display_icon.strip().strip('"').strip("'")
    no_index = re.sub(r",\s*-?\d+$", "", stripped).strip().strip('"').strip("'")
    expanded = os.path.expandvars(no_index).strip()
    if not expanded or not (
        os.path.isabs(expanded)
        or _WINDOWS_DRIVE_RE.match(expanded)
        or expanded.startswith("\\\\")
    ):
        return None
    return expanded


def _read_uninstall_version(executable: Path) -> str | None:
    """Version réelle d'un ``.exe`` d'après les clés ``Uninstall``.

    Agisoft laisse ``FileVersion`` à ``1.0.0.1`` ; la vraie version
    (ex. ``2.2.1``) est le ``DisplayVersion`` de l'installeur. Retourne
    la plus récente des entrées Metashape (``Publisher`` absent ou
    « agisoft ») dont ``InstallLocation`` ou ``DisplayIcon`` correspond
    au dossier (ou au ``.exe``). À défaut, si le dossier est un
    ``InstallDir`` ou chemin standard, retourne la plus récente de même
    édition sans ``InstallLocation`` (même avec ``DisplayIcon`` autre).
    ``None`` hors Windows ou sans résultat.
    """
    if winreg is None or sys.platform != "win32":
        return None

    target_exe = _norm_win_path(executable)
    target_dir = _norm_win_path(executable.parent)
    uninstall_roots: tuple[tuple[int, str, int], ...] = (
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
            winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
            winreg.KEY_READ | winreg.KEY_WOW64_32KEY,
        ),
        (
            winreg.HKEY_CURRENT_USER,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
            winreg.KEY_READ,
        ),
    )

    exact_matches: list[str] = []
    unlocated: list[tuple[str, str]] = []
    for hive, root_path, access in uninstall_roots:
        try:  # pragma: no cover - Windows uniquement
            with winreg.OpenKey(hive, root_path, 0, access) as root:
                subkey_count, _, _ = winreg.QueryInfoKey(root)
                for index in range(subkey_count):
                    try:
                        subname = winreg.EnumKey(root, index)
                        with winreg.OpenKey(root, subname) as subkey:
                            display_name = _reg_query_str(subkey, "DisplayName")
                            display_version = _reg_query_str(subkey, "DisplayVersion")
                            if not display_name or not display_version:
                                continue
                            if "metashape" not in display_name.casefold():
                                continue
                            publisher = _reg_query_str(subkey, "Publisher")
                            if publisher and "agisoft" not in publisher.casefold():
                                continue

                            install_location = _reg_query_str(subkey, "InstallLocation").strip('"').strip()
                            if install_location:
                                if _norm_win_path(install_location) == target_dir:
                                    exact_matches.append(display_version)
                                continue

                            display_icon = _reg_query_str(subkey, "DisplayIcon")
                            if display_icon:
                                icon_path = _parse_display_icon_path(display_icon)
                                if icon_path and (
                                    _norm_win_path(icon_path) == target_exe
                                    or _norm_win_path(Path(icon_path).parent) == target_dir
                                ):
                                    exact_matches.append(display_version)
                                    continue

                            unlocated.append((display_name, display_version))
                    except OSError:
                        continue
        except OSError:
            continue

    if exact_matches:
        return max(exact_matches, key=parse_version)

    # Entrées sans InstallLocation (y compris DisplayIcon non concordant) :
    # retenues seulement si le dossier est un InstallDir ou un chemin
    # standard, et si l'édition correspond.
    if unlocated:
        expected_edition: str | None = None
        for hive_name, key_path in _REGISTRY_KEYS:
            install_dir = read_registry_install_dir(hive_name, key_path)
            if install_dir and install_dir.strip().strip('"').strip():
                if _norm_win_path(install_dir) == target_dir:
                    expected_edition = "pro" if "pro" in key_path.casefold() else "standard"
                    break
        if expected_edition is None:
            for standard in _STANDARD_PATHS:
                if _norm_win_path(Path(standard).parent) == target_dir:
                    expected_edition = "pro" if "pro" in standard.casefold() else "standard"
                    break
        if expected_edition is not None:
            edition_matches: list[str] = []
            for display_name, display_version in unlocated:
                lowered = display_name.casefold()
                if expected_edition == "pro":
                    if "pro" in lowered or ("standard" not in lowered and len(unlocated) == 1):
                        edition_matches.append(display_version)
                else:
                    if "standard" in lowered or ("pro" not in lowered and len(unlocated) == 1):
                        edition_matches.append(display_version)
            if edition_matches:
                return max(edition_matches, key=parse_version)

    return None


#: Alias utilisés par les appelants, remplaçables en test.
read_registry_install_dir = _read_registry_install_dir
get_exe_version_string = _get_exe_version_string
read_uninstall_version = _read_uninstall_version
is_metashape_running = _is_metashape_running


# ---------------------------------------------------------------------------
# Édition et installation.
# ---------------------------------------------------------------------------


class MetashapeEdition(StrEnum):
    """Édition détectée de Metashape."""

    PRO = "pro"
    STANDARD = "standard"
    UNKNOWN = "unknown"

    @property
    def can_create_project(self) -> bool:
        """Faux seulement pour l'édition Standard (sans API Python)."""
        return self is not MetashapeEdition.STANDARD

    @property
    def label(self) -> str:
        return {
            MetashapeEdition.PRO: "Professionnelle",
            MetashapeEdition.STANDARD: "Standard",
            MetashapeEdition.UNKNOWN: "Inconnue",
        }[self]


@dataclass(frozen=True, slots=True)
class MetashapeInstallation:
    """Installation Metashape retenue.

    ``source`` est la provenance : ``config``, ``environment``,
    ``registry:<clé>``, ``standard``, ou vide si inconnue.
    """

    executable: Path
    version: str | None
    edition: MetashapeEdition
    source: str

    @property
    def version_tuple(self) -> tuple[int, ...]:
        return parse_version(self.version)

    @property
    def can_create_project(self) -> bool:
        return self.edition.can_create_project


def parse_version(text: str | None) -> tuple[int, ...]:
    """Version comparable : ``"2.2.1.19036"`` → ``(2, 2, 1, 19036)``.

    Retient le premier groupe de nombres séparés par des points ; tuple
    vide s'il n'y en a pas. Les tuples se comparent dans l'ordre des
    versions (``(2, 2) > (1, 8)``, ``(2, 2, 1) > (2, 2)``).
    """
    if not text:
        return ()
    match = re.search(r"(\d+(?:\.\d+)*)", str(text))
    if not match:
        return ()
    return tuple(int(part) for part in match.group(1).split("."))


# ---------------------------------------------------------------------------
# Détection.
# ---------------------------------------------------------------------------


def _explicit_executable(value: str) -> Path | None:
    """Résout un chemin explicite (configuration ou ``METASHAPE_PATH``).

    ``~``, variables d'environnement et guillemets encadrants sont traités ;
    un dossier est complété en ``metashape.exe`` (ou binaire Linux le cas
    échéant). ``None`` si la cible n'est pas un fichier.
    """
    cleaned = str(value).strip().strip('"').strip("'").strip()
    if not cleaned:
        return None
    expanded = Path(os.path.expandvars(cleaned)).expanduser()
    if expanded.is_dir():
        candidates = (
            ("metashape.exe",)
            if sys.platform == "win32"
            else ("metashape.exe", "metashape.sh", "metashape")
        )
        for name in candidates:
            candidate = expanded / name
            if candidate.is_file():
                return candidate
        return None
    return expanded if expanded.is_file() else None


def _explicit_candidates(config: Mapping[str, object] | None) -> list[tuple[Path, str]]:
    """Résout les sources explicites (configuration puis variable d'env)."""
    results: list[tuple[Path, str]] = []
    explicit = _section(config, "metashape").get("executable_path")
    if explicit:
        resolved = _explicit_executable(str(explicit))
        if resolved is None:
            LOGGER.warning(
                "metashape.executable_path ne pointe vers aucun exécutable : %s", explicit
            )
        else:
            results.append((resolved, "config"))

    env_value = os.environ.get(METASHAPE_PATH_ENV)
    if env_value:
        resolved = _explicit_executable(env_value)
        if resolved is not None:
            results.append((resolved, "environment"))
    return results


def _first_explicit_candidate(
    config: Mapping[str, object] | None,
) -> tuple[Path, str] | None:
    """Résout la première source explicite valide sans travail superflu."""
    explicit = _section(config, "metashape").get("executable_path")
    if explicit:
        resolved = _explicit_executable(str(explicit))
        if resolved is not None:
            return (resolved, "config")
        LOGGER.warning(
            "metashape.executable_path ne pointe vers aucun exécutable : %s", explicit
        )

    env_value = os.environ.get(METASHAPE_PATH_ENV)
    if env_value:
        resolved = _explicit_executable(env_value)
        if resolved is not None:
            return (resolved, "environment")
    return None


def _collect_candidates(
    config: Mapping[str, object] | None,
    *,
    include_explicit: bool = True,
) -> list[tuple[Path, str]]:
    """Couples ``(exécutable, provenance)`` d'installations existantes.

    Ordre : chemins explicites (si ``include_explicit``), registre, puis
    chemins standards ; doublons éliminés par chemin normalisé. La
    provenance (``config``, ``environment``, ``registry:<clé>``,
    ``standard``) sert à la détection d'édition.
    """
    candidates: list[tuple[Path, str]] = []
    seen: set[str] = set()

    def add(path: Path | None, source: str) -> None:
        if path is None or not path.is_file():
            return
        key = os.path.normcase(os.path.abspath(str(path)))
        if key in seen:
            return
        seen.add(key)
        candidates.append((path, source))

    if include_explicit:
        for path, source in _explicit_candidates(config):
            add(path, source)

    for hive_name, key_path in _REGISTRY_KEYS:
        value = read_registry_install_dir(hive_name, key_path)
        if not value:
            continue
        cleaned = os.path.expandvars(str(value).strip().strip('"').strip("'")).strip()
        if not cleaned or cleaned in (".", ".."):
            continue
        candidate = Path(cleaned)
        if candidate.is_dir():
            candidate = candidate / "metashape.exe"
        add(candidate if candidate.is_file() else None, f"registry:{key_path}")

    for standard in _STANDARD_PATHS:
        add(Path(standard), "standard")

    return candidates


def _detect_edition(executable: Path, source: str) -> MetashapeEdition:
    """Édition déduite du nom de produit, de la provenance et du dossier."""
    product = metashape_product_name(executable)
    path_is_pro = "metashape pro" in str(executable.parent).casefold()
    if product:
        lowered = product.casefold()
        if "pro" in lowered:  # « Professional » contient « pro »
            return MetashapeEdition.PRO
        if "standard" in lowered:
            return MetashapeEdition.STANDARD
        if "metashape" in lowered:
            # « Agisoft Metashape » sans mention d'édition : indices de
            # provenance et de chemin.
            if path_is_pro:
                return MetashapeEdition.PRO
            if source.startswith("registry:"):
                return (
                    MetashapeEdition.PRO
                    if "pro" in source.casefold()
                    else MetashapeEdition.STANDARD
                )
            return MetashapeEdition.UNKNOWN
    if source.startswith("registry:"):
        return (
            MetashapeEdition.PRO
            if "pro" in source.casefold()
            else MetashapeEdition.STANDARD
        )
    if path_is_pro:
        return MetashapeEdition.PRO
    parent = executable.parent.name.casefold()
    if executable.suffix.lower() == ".exe" and parent in {"metashape", "agisoft metashape"}:
        return MetashapeEdition.STANDARD
    return MetashapeEdition.UNKNOWN


def _installation_for(
    executable: Path,
    source: str,
    *,
    version: str | None | object = _UNSET,
) -> MetashapeInstallation:
    """Installation (version, édition) d'un exécutable ; journalisée."""
    exe_path = Path(executable)
    resolved_version = cast(
        str | None,
        metashape_version(exe_path) if version is _UNSET else version,
    )
    installation = MetashapeInstallation(
        executable=exe_path,
        version=resolved_version,
        edition=_detect_edition(exe_path, source),
        source=source,
    )
    LOGGER.info(
        "Metashape retenu : %s (version %s, édition %s, source %s)",
        installation.executable,
        installation.version or "inconnue",
        installation.edition.label,
        source or "non précisée",
    )
    return installation


def detect_installation(
    config: Mapping[str, object] | None = None,
) -> MetashapeInstallation | None:
    """Installation Metashape retenue ; ``None`` si introuvable.

    Un chemin explicite valide (configuration, puis ``METASHAPE_PATH``)
    est retenu tel quel ; un chemin de configuration invalide est
    signalé, puis ignoré. Sinon, parmi les installations du registre et
    des chemins standards, la version la plus récente l'emporte ; à
    égalité, ou si aucune version n'est lisible, la première trouvée.
    """
    chosen_explicit = _first_explicit_candidate(config)
    if chosen_explicit is not None:
        return _installation_for(chosen_explicit[0], chosen_explicit[1])

    candidates = _collect_candidates(config, include_explicit=False)
    if not candidates:
        return None

    chosen_path, chosen_source = candidates[0]
    chosen_version = metashape_version(chosen_path)
    best_key = parse_version(chosen_version)
    for path, source in candidates[1:]:
        version = metashape_version(path)
        key = parse_version(version)
        if key and (not best_key or key > best_key):
            chosen_path, chosen_source = path, source
            chosen_version, best_key = version, key

    return _installation_for(chosen_path, chosen_source, version=chosen_version)


def find_metashape_executable(config: Mapping[str, object] | None = None) -> Path:
    """Chemin de ``metashape.exe`` ; lève ``MetashapeNotFoundError``."""
    installation = detect_installation(config)
    if installation is None:
        raise MetashapeNotFoundError(
            "Metashape introuvable. Configurez le chemin dans les paramètres "
            "(metashape.executable_path), la variable d'environnement "
            f"{METASHAPE_PATH_ENV}, ou vérifiez l'installation."
        )
    return installation.executable


def detect_metashape(config: Mapping[str, object] | None = None) -> Path | None:
    """Chemin de ``metashape.exe``, ou ``None`` si introuvable."""
    installation = detect_installation(config)
    return installation.executable if installation is not None else None


def _is_placeholder_exe_version(version: str | None) -> bool:
    """Vrai si la version du ``.exe`` est absente ou factice."""
    if not version:
        return True
    cleaned = version.strip()
    return cleaned in _PLACEHOLDER_EXE_VERSIONS or parse_version(cleaned) in {
        (1, 0, 0, 1),
        (1, 0, 0, 0),
    }


def metashape_version(executable: Path) -> str | None:
    """Version de Metashape.

    ``FileVersion`` du ``.exe`` si elle n'est pas factice, sinon
    ``DisplayVersion`` des clés ``Uninstall`` ; ``None`` si inconnue.
    """
    exe = Path(executable)
    exe_version = get_exe_version_string(exe, "FileVersion")
    if not _is_placeholder_exe_version(exe_version):
        return exe_version
    return read_uninstall_version(exe)


def metashape_product_name(executable: Path) -> str | None:
    """``ProductName`` des ressources du ``.exe`` (édition)."""
    return get_exe_version_string(Path(executable), "ProductName")


def is_standard_edition(executable: Path) -> bool:
    """Vrai si l'édition détectée est Standard (sans API Python).

    Sans provenance de registre : ``create_and_open`` affine la
    détection avec la provenance de l'exécutable.
    """
    return _detect_edition(Path(executable), source="") is MetashapeEdition.STANDARD


def is_api_version_1x(executable: Path) -> bool:
    """Vrai si la version détectée est antérieure à 2.x.

    ``False`` si la version est inconnue.
    """
    version = parse_version(metashape_version(executable))
    return bool(version) and version[0] < 2


def _installation_context(
    executable: Path, config: Mapping[str, object] | None
) -> MetashapeInstallation:
    """Édition et version de l'exécutable utilisé pour la création."""
    exe_path = Path(executable)
    target_norm = _norm_win_path(exe_path)
    source = ""
    explicit = _first_explicit_candidate(config)
    if explicit is not None and _norm_win_path(explicit[0]) == target_norm:
        source = explicit[1]
    else:
        for candidate, candidate_source in _collect_candidates(config, include_explicit=False):
            if _norm_win_path(candidate) == target_norm:
                source = candidate_source
                break
    return _installation_for(exe_path, source=source)


# ---------------------------------------------------------------------------
# Script d'import et liste d'images.
# ---------------------------------------------------------------------------


#: Noms des fichiers écrits dans ``prep_dir`` (``_prep`` par défaut).
IMPORT_SCRIPT_NAME = "metashape_import.py"
IMAGES_LIST_NAME = "images.txt"
IMPORT_LOG_NAME = "metashape_import.log"
#: Préfixe de la ligne JSON de résumé imprimée par le script d'import.
_IMPORT_SUMMARY_PREFIX = "__PDFA_IMPORT_SUMMARY__:"
#: Nombre maximal de fichiers ignorés cités dans le message final.
_MAX_IGNORED_DISPLAY = 10


@dataclass(frozen=True, slots=True)
class ImportArtifacts:
    """Artefacts de l'import headless.

    Le script et la liste d'images sont écrits dans ``prep_dir`` ;
    ``psx_path`` est le projet à créer, ``image_count`` le nombre
    d'images listées. ``images_identity`` et ``script_identity``
    enregistrent l'identité ``lstat`` des fichiers créés par le run afin
    de refuser toute suppression substituée.
    """

    script_path: Path
    images_path: Path
    psx_path: Path
    image_count: int
    images_identity: tuple[int, int, int, int] | None = None
    script_identity: tuple[int, int, int, int] | None = None


def load_dataset_name(source: Path, config: Mapping[str, object]) -> str | None:
    """Nom de dataset lu et validé dans ``preparation_manifest.json``.

    ``None`` si le fichier est absent, illisible, sans nom ou invalide.
    """
    prep_dir = _resolve_prep_dir(source, config)
    manifest = prep_dir / "preparation_manifest.json"
    try:
        manifest = safe_dataset_path(source, manifest.relative_to(source))
        if not manifest.is_file():
            return None
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        LOGGER.warning("Manifeste de préparation illisible (%s) : %s", manifest, exc)
        return None
    if not isinstance(payload, dict):
        return None
    name = payload.get("dataset_name")
    if not isinstance(name, str) or not name.strip():
        return None
    try:
        return _validate_dataset_name(name)
    except ValueError:
        LOGGER.warning("Nom de dataset invalide ignoré dans %s : %r", manifest, name)
        return None


def _preparation_exploitable_rows(source: Path, config: Mapping[str, object]) -> list[dict[str, str]]:
    """Lignes exploitables du journal de correspondance.

    Une ligne l'est si son statut est ``Accepted`` et son résultat
    ``renamed`` ou ``skipped_already_done``. Le journal étant en ajout
    seul, seule la dernière ligne de chaque source compte. Liste vide si
    le fichier est absent ; lève :class:`PreparationRefusedError` si le
    journal est illisible ou corrompu.
    """
    prep_dir = _resolve_prep_dir(source, config)
    mapping = prep_dir / MAPPING_FILENAME
    try:
        mapping = safe_dataset_path(source, mapping.relative_to(source))
    except (OSError, ValueError):
        return []
    if not mapping.is_file():
        return []
    rows = read_mapping_rows(mapping)
    latest: dict[str | int, dict[str, str]] = {}
    for index, row in enumerate(rows):
        latest[row.get("source_relative_path") or index] = row
    return [
        row
        for row in latest.values()
        if is_operation_usable_for_metashape(
            row.get("status", ""), row.get("operation_result", "")
        )
    ]


def has_exploitable_preparation(source: Path, config: Mapping[str, object]) -> bool:
    """Vrai si le journal a une ligne exploitable (disque non vérifié).

    Lève :class:`PreparationRefusedError` si le journal est corrompu.
    """
    return bool(_preparation_exploitable_rows(source, config))


def _load_plan_lookup(
    source: Path, config: Mapping[str, object]
) -> tuple[str, dict[str, Mapping[str, object]]] | None:
    """Charge ``preparation_plan.json`` et indexe ses opérations validées.

    Applique les mêmes validations de schéma/mode que
    ``DatasetPreparer.load_plan()`` (schéma v1, algorithme d'empreinte, mode
    d'intégrité, empreinte partielle et SHA-256 complet requis en mode
    ``full`` pour une opération prête). Retourne
    ``(mode_d_intégrité, opérations_par_chemin_source)`` ; ``None`` si le plan
    est absent, illisible ou invalide.
    """
    prep_dir = _resolve_prep_dir(source, config)
    plan_path = prep_dir / PLAN_FILENAME
    try:
        plan_path = safe_dataset_path(source, plan_path.relative_to(source))
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        if not isinstance(exc, FileNotFoundError):
            LOGGER.warning("Plan de préparation illisible (%s) : %s", plan_path, exc)
        return None

    def reject(reason: str) -> None:
        LOGGER.warning("Plan de préparation invalide (%s) : %s", plan_path, reason)

    if not isinstance(plan, dict):
        reject("objet JSON attendu")
        return None
    if plan.get("schema_version") != PLAN_SCHEMA_VERSION:
        reject(
            f"schéma {plan.get('schema_version')!r} non pris en charge "
            f"(attendu : {PLAN_SCHEMA_VERSION})"
        )
        return None
    mode = plan.get("integrity_mode")
    if not isinstance(mode, str) or mode not in _PLAN_INTEGRITY_MODES:
        reject(f"mode d'intégrité inconnu : {mode!r}")
        return None
    if plan.get("integrity_fingerprint_algorithm") != FINGERPRINT_ALGORITHM:
        reject(
            "algorithme d'empreinte absent ou incompatible "
            f"({plan.get('integrity_fingerprint_algorithm')!r})"
        )
        return None
    dataset_name = plan.get("dataset_name")
    if not isinstance(dataset_name, str) or not dataset_name.strip():
        reject("dataset_name absent ou invalide")
        return None
    operations = plan.get("operations")
    if not isinstance(operations, list):
        reject("liste « operations » absente ou invalide")
        return None

    by_source: dict[str, Mapping[str, object]] = {}
    seen_sources: set[str] = set()
    seen_destinations: set[str] = set()
    for index, entry in enumerate(operations, start=1):
        if not isinstance(entry, dict):
            reject(f"opération n°{index} invalide (objet attendu)")
            return None
        status = entry.get("status")
        if not isinstance(status, str) or status not in _PLAN_STATUS_CODES:
            reject(f"opération n°{index} invalide (statut inconnu : {status!r})")
            return None
        source_rel = entry.get("source_relative_path")
        if not _is_safe_plan_relative_path(source_rel):
            reject(f"opération n°{index} invalide (source relative non sûre)")
            return None
        assert isinstance(source_rel, str)
        for field in ("source_size_bytes", "source_mtime_ns"):
            value = entry.get(field)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                reject(
                    f"opération n°{index} invalide ({field} doit être un entier >= 0)"
                )
                return None
        preflight = entry.get("preflight_result", "ready")
        if not isinstance(preflight, str) or preflight not in _PLAN_PREFLIGHT_RESULTS:
            reject(
                f"opération n°{index} invalide (preflight_result inconnu : {preflight!r})"
            )
            return None
        fingerprint = entry.get("source_integrity_fingerprint")
        if fingerprint is not None and not isinstance(fingerprint, str):
            reject(
                f"opération n°{index} invalide (source_integrity_fingerprint doit être "
                "une chaîne ou null)"
            )
            return None
        sha_full = entry.get("source_sha256_full")
        if sha_full is not None and not isinstance(sha_full, str):
            reject(
                f"opération n°{index} invalide (source_sha256_full doit être "
                "une chaîne ou null)"
            )
            return None
        destination = entry.get("destination_relative_path")
        if destination is not None and not _is_safe_plan_relative_path(destination):
            reject(f"opération n°{index} invalide (destination relative non sûre)")
            return None
        if preflight == "ready":
            if not isinstance(fingerprint, str) or not fingerprint.strip():
                reject(f"opération n°{index} : empreinte partielle absente")
                return None
            if mode == "full" and (
                not isinstance(sha_full, str) or not sha_full.strip()
            ):
                reject(f"opération n°{index} : SHA-256 complet absent en mode full")
                return None
            if destination is None:
                reject(f"opération n°{index} : destination absente")
                return None
            dest_key = os.path.normcase(destination)
            if dest_key in seen_destinations:
                reject(f"opération n°{index} : destination dupliquée")
                return None
            seen_destinations.add(dest_key)
        source_key = os.path.normcase(source_rel)
        if source_key in seen_sources:
            reject(f"opération n°{index} : source dupliquée")
            return None
        seen_sources.add(source_key)
        by_source[source_rel] = entry
    return mode, by_source


def _verify_entry_identity(
    source: Path, mode: str, entry: Mapping[str, object], row: Mapping[str, str]
) -> bool:
    """Vrai si le fichier de destination correspond à l'entrée du plan.

    Taille et date de modification, puis empreinte d'intégrité et, en dernier
    recours seulement, SHA-256 complet en mode ``full``. En mode ``full``,
    l'absence de ``source_sha256_full`` rend la vérification invalide sans
    aucun calcul.
    """
    if mode not in _PLAN_INTEGRITY_MODES:
        return False
    expected_sha = entry.get("source_sha256_full")
    if mode == "full" and (
        not isinstance(expected_sha, str) or not expected_sha.strip()
    ):
        return False
    dest_rel = str(row.get("destination_relative_path", ""))
    if not _is_safe_root_filename(dest_rel):
        return False
    try:
        destination = safe_dataset_path(source, dest_rel)
    except (OSError, ValueError):
        return False
    expected_size = _safe_int(entry.get("source_size_bytes"))
    expected_mtime = _safe_int(entry.get("source_mtime_ns"))
    if expected_size is None or expected_mtime is None:
        return False
    try:
        stat = extended_path(destination).stat()
        if stat.st_size != expected_size or stat.st_mtime_ns != expected_mtime:
            return False
        if entry.get("source_integrity_fingerprint"):
            if compute_integrity_fingerprint(destination) != entry["source_integrity_fingerprint"]:
                return False
        if mode == "full":
            if not isinstance(expected_sha, str):
                return False
            if compute_sha256_full(destination) != expected_sha:
                return False
    except OSError:
        return False
    return True


def _allowed_extensions(scan_cfg: Mapping[str, object]) -> set[str]:
    allowed: set[str] = set()
    for key in ("pixel_extensions", "metadata_only_extensions"):
        raw = scan_cfg.get(key, ())
        if isinstance(raw, (str, bytes)) or not isinstance(raw, Iterable):
            continue
        for ext in raw:
            if isinstance(ext, str) and ext:
                allowed.add(ext.lower())
    return allowed


def build_images_list(
    source: Path, config: Mapping[str, object]
) -> tuple[list[Path], int]:
    """Images conservées d'après le journal de correspondance.

    Sont écartées les lignes sans destination, hors racine, d'extension
    non scannée ou absentes du disque ; pour ``skipped_already_done``,
    l'identité est revérifiée par rapport au plan. Retourne
    ``(chemins_triés, nombre_de_lignes_écartées)``.
    """
    abs_source = _abs_path(source)
    resolved_source = abs_source.resolve()
    allowed = _allowed_extensions(_section(config, "scan"))
    rows = _preparation_exploitable_rows(abs_source, config)
    loaded_plan = _load_plan_lookup(abs_source, config)
    paths: set[Path] = set()
    discarded = 0
    for row in rows:
        destination_rel = row.get("destination_relative_path", "")
        if not _is_safe_root_filename(destination_rel):
            discarded += 1  # jamais de sous-dossier ni d'évasion dans images.txt
            continue
        path = abs_source / destination_rel
        try:
            if path.resolve().parent != resolved_source:
                discarded += 1
                continue
            path = safe_dataset_path(abs_source, destination_rel)
        except (OSError, ValueError):
            discarded += 1
            continue
        if path.suffix.lower() not in allowed:
            discarded += 1
            continue
        if not path.is_file():
            LOGGER.warning("Destination absente, écartée de images.txt : %s", destination_rel)
            discarded += 1
            continue
        if row.get("operation_result") == "skipped_already_done":
            verified = (
                loaded_plan is not None
                and (entry := loaded_plan[1].get(str(row.get("source_relative_path", "")))) is not None
                and _verify_entry_identity(abs_source, loaded_plan[0], entry, row)
            )
            if not verified:
                LOGGER.warning(
                    "Identité non conforme au plan, écartée de images.txt : %s", destination_rel
                )
                discarded += 1
                continue
        paths.add(path)
    return sorted(paths), discarded


def _render_import_script(images_path: Path, psx_path: Path) -> str:
    """Script exécuté par Metashape en mode headless."""
    return (
        "import json\n"
        "import os\n"
        "import sys\n"
        "import Metashape\n"
        "\n"
        "\n"
        "def _norm_path(value):\n"
        "    return os.path.normcase(os.path.normpath(str(value)))\n"
        "\n"
        "\n"
        "def _extract_cam_path(cam):\n"
        "    photo = getattr(cam, 'photo', None)\n"
        "    return getattr(photo, 'path', None) if photo is not None else None\n"
        "\n"
        "\n"
        "doc = Metashape.Document()\n"
        "chunk = doc.addChunk()\n"
        f"with open({repr(str(images_path))}, encoding=\"utf-8\") as f:\n"
        "    photos = [line.rstrip('\\r\\n') for line in f if line.strip()]\n"
        "\n"
        "batches = {}\n"
        "for path in photos:\n"
        "    ext = os.path.splitext(path)[1].lower() or '(sans extension)'\n"
        "    batches.setdefault(ext, []).append(path)\n"
        "\n"
        "ignored_counts_by_ext = {}\n"
        "ignored_files = []\n"
        "errors_by_ext = {}\n"
        "\n"
        "requested_by_ext = ', '.join(f'{ext} {len(batch)}' for ext, batch in batches.items())\n"
        "if requested_by_ext:\n"
        "    print(f'{len(photos)} photos demandées : {requested_by_ext}', flush=True)\n"
        "else:\n"
        "    print('0 photos demandées', flush=True)\n"
        "\n"
        "for ext, batch in batches.items():\n"
        "    before = len(chunk.cameras)\n"
        "    try:\n"
        "        chunk.addPhotos(batch)\n"
        "    except Exception as exc:\n"
        "        errors_by_ext[ext] = str(exc)\n"
        "    after = len(chunk.cameras)\n"
        "    added = max(0, after - before)\n"
        "    missing = max(0, len(batch) - added)\n"
        "    if missing > 0:\n"
        "        ignored_counts_by_ext[ext] = missing\n"
        "        if added == 0:\n"
        "            ignored_files.extend(os.path.basename(p) for p in batch)\n"
        "        else:\n"
        "            imported_norms = set()\n"
        "            imported_names = set()\n"
        "            for cam in chunk.cameras[before:after]:\n"
        "                cam_path = _extract_cam_path(cam)\n"
        "                if cam_path:\n"
        "                    imported_norms.add(_norm_path(cam_path))\n"
        "                    imported_names.add(os.path.normcase(os.path.basename(str(cam_path))))\n"
        "            missing_exact = [p for p in batch if _norm_path(p) not in imported_norms]\n"
        "            if len(missing_exact) == missing:\n"
        "                ignored_files.extend(os.path.basename(p) for p in missing_exact)\n"
        "            else:\n"
        "                missing_by_name = [\n"
        "                    p for p in batch\n"
        "                    if os.path.normcase(os.path.basename(p)) not in imported_names\n"
        "                ]\n"
        "                if len(missing_by_name) == missing:\n"
        "                    ignored_files.extend(os.path.basename(p) for p in missing_by_name)\n"
        "    err = errors_by_ext.get(ext)\n"
        "    detail = f' ({err})' if err else ''\n"
        "    print(\n"
        "        f'  - {ext} : {added} importées / {len(batch)} demandées, '\n"
        "        f'{missing} ignorées{detail}',\n"
        "        flush=True,\n"
        "    )\n"
        "\n"
        "summary = {\n"
        "    'requested': len(photos),\n"
        "    'imported': len(chunk.cameras),\n"
        "    'ignored_counts_by_ext': ignored_counts_by_ext,\n"
        "    'ignored_files': ignored_files if len(chunk.cameras) > 0 else [],\n"
        "    'errors_by_ext': errors_by_ext,\n"
        "}\n"
        "\n"
        "if len(chunk.cameras) == 0:\n"
        "    print(\n"
        "        f'Erreur : aucune photographie prise en charge par Metashape '\n"
        "        f'(0 / {len(photos)}).'\n"
        "    )\n"
        "    for ext, count in ignored_counts_by_ext.items():\n"
        "        err = errors_by_ext.get(ext)\n"
        "        detail = f' ({err})' if err else ''\n"
        "        print(f'  - {ext} : {count} refusée(s)/ignorée(s){detail}')\n"
        f"    print('\\n' + {repr(_IMPORT_SUMMARY_PREFIX)} + json.dumps(summary, ensure_ascii=True), flush=True)\n"
        "    sys.exit(1)\n"
        "\n"
        f"doc.save({repr(str(psx_path))})\n"
        "print(f\"Projet créé : {len(chunk.cameras)} photos\")\n"
        "if len(chunk.cameras) < len(photos) or ignored_counts_by_ext:\n"
        "    ignored_total = sum(ignored_counts_by_ext.values()) or max(0, len(photos) - len(chunk.cameras))\n"
        "    print(\n"
        "        f'Avertissement : {ignored_total} photographie(s) ignorée(s) '\n"
        "        f'sur {len(photos)}.'\n"
        "    )\n"
        "    for ext, count in ignored_counts_by_ext.items():\n"
        "        err = errors_by_ext.get(ext)\n"
        "        detail = f' ({err})' if err else ''\n"
        "        print(f'  - {ext} : {count} ignorée(s){detail}')\n"
        "    if ignored_files:\n"
        "        print('Fichiers ignorés : ' + ', '.join(ignored_files))\n"
        f"print('\\n' + {repr(_IMPORT_SUMMARY_PREFIX)} + json.dumps(summary, ensure_ascii=True), flush=True)\n"
    )


def write_import_artifacts(
    source: Path,
    config: Mapping[str, object],
    psx_path: Path,
    images: Sequence[Path] | None = None,
) -> ImportArtifacts:
    """Écrit la liste d'images et le script d'import dans ``prep_dir``.

    ``images`` vaut par défaut ``build_images_list`` ; le dossier est
    créé si besoin. Tous les chemins embarqués sont absolus. Les artefacts
    sont créés exclusivement (``"x"``) : si les noms par défaut existent
    déjà (diagnostic d'un run précédent), des noms suffixés par un jeton de
    run sont utilisés sans jamais écraser l'existant.
    """
    abs_source = _abs_path(source)
    abs_psx = _abs_path(psx_path)
    try:
        psx_relative = abs_psx.relative_to(abs_source)
    except ValueError as exc:
        raise ValueError(f"Projet Metashape hors du dataset : {abs_psx}") from exc
    safe_dataset_path(abs_source, psx_relative)
    prep_dir = _resolve_prep_dir(abs_source, config)
    prep_dir.mkdir(parents=True, exist_ok=True)
    if images is None:
        images_list, _discarded = build_images_list(abs_source, config)
    else:
        images_list = [_abs_path(p) for p in images]
    lines: list[str] = []
    for p in images_list:
        text = os.fspath(p)
        if "\n" in text or "\r" in text or "\x00" in text:
            raise ValueError(f"Chemin d'image invalide pour images.txt : {text!r}")
        try:
            image_relative = p.relative_to(abs_source)
        except ValueError as exc:
            raise ValueError(f"Image hors du dataset : {p}") from exc
        safe_dataset_path(abs_source, image_relative)
        lines.append(f"{text}\n")

    # Valide les noms de base même s'ils existent (refus des liens/reparse).
    base_images_rel = (prep_dir / IMAGES_LIST_NAME).relative_to(abs_source)
    base_script_rel = (prep_dir / IMPORT_SCRIPT_NAME).relative_to(abs_source)
    safe_dataset_path(abs_source, base_images_rel)
    safe_dataset_path(abs_source, base_script_rel)

    def create_pair(images_name: str, script_name: str) -> ImportArtifacts | None:
        images_path = safe_dataset_path(
            abs_source, (prep_dir / images_name).relative_to(abs_source)
        )
        script_path = safe_dataset_path(
            abs_source, (prep_dir / script_name).relative_to(abs_source)
        )
        created: list[Path] = []
        try:
            with images_path.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write("".join(lines))
            created.append(images_path)
            script = _render_import_script(images_path, abs_psx)
            with script_path.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(script)
            created.append(script_path)
        except FileExistsError:
            for path in created:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            return None
        except BaseException:
            for path in created:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        return ImportArtifacts(
            script_path=script_path,
            images_path=images_path,
            psx_path=abs_psx,
            image_count=len(images_list),
            images_identity=_path_identity(images_path),
            script_identity=_path_identity(script_path),
        )

    base_images = prep_dir / IMAGES_LIST_NAME
    base_script = prep_dir / IMPORT_SCRIPT_NAME
    if not os.path.lexists(base_images) and not os.path.lexists(base_script):
        result = create_pair(IMAGES_LIST_NAME, IMPORT_SCRIPT_NAME)
        if result is not None:
            return result
    for _ in range(100):
        token = uuid.uuid4().hex[:12]
        result = create_pair(f"images_{token}.txt", f"metashape_import_{token}.py")
        if result is not None:
            return result
    raise OSError("Impossible de créer des artefacts d'import uniques dans le dossier de préparation.")


def _cleanup_import_artifacts(artifacts: ImportArtifacts) -> None:
    """Supprime les artefacts transitoires créés par le run, sans substitution.

    Chaque fichier n'est supprimé que si son identité ``lstat`` correspond à
    celle enregistrée à la création ; une erreur est journalisée, jamais levée.
    """
    for path, identity in (
        (artifacts.images_path, artifacts.images_identity),
        (artifacts.script_path, artifacts.script_identity),
    ):
        try:
            if path.is_symlink():
                LOGGER.warning(
                    "Artefact d'import devenu lien, suppression refusée : %s", path
                )
                continue
            if identity is None or _path_identity(path) != identity:
                LOGGER.warning(
                    "Artefact d'import absent du run ou substitué, suppression refusée : %s",
                    path,
                )
                continue
            if path.is_file():
                path.unlink()
                LOGGER.debug("Artefact transitoire supprimé : %s", path)
        except OSError as exc:
            LOGGER.warning("Suppression impossible de %s : %s", path, exc)


def _split_summary_marker(output: str) -> tuple[str, str | None]:
    """Sépare la sortie lisible de la ligne de marqueur du résumé.

    Retourne ``(sortie, ligne_de_marqueur ou None)`` ; avec plusieurs
    marqueurs, le dernier est retourné.
    """
    if not output:
        return "", None
    kept_lines: list[str] = []
    marker_line: str | None = None
    for line in output.splitlines():
        if line.strip().startswith(_IMPORT_SUMMARY_PREFIX):
            marker_line = line.strip()
            continue
        kept_lines.append(line)
    return "\n".join(kept_lines).strip(), marker_line


def _parse_import_summary(output: str) -> tuple[str, dict[str, Any] | None]:
    """Extrait le résumé JSON émis par ``metashape_import.py``.

    Retourne ``(sortie_sans_marqueur, résumé)``. Sans marqueur, le
    résumé est ``None`` (cas d'un double de test). Si le JSON est
    invalide ou n'est pas un objet, la sortie complète est conservée.
    """
    clean, marker_line = _split_summary_marker(output)
    if marker_line is None:
        return clean, None
    raw = marker_line[len(_IMPORT_SUMMARY_PREFIX):]
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return output.strip(), None
    if not isinstance(parsed, dict):
        return output.strip(), None
    return clean, parsed


def _format_ignored_extensions(summary: Mapping[str, Any]) -> str:
    """Formats ignorés « ext : n (erreur) », séparés par des virgules.

    Inclut aussi les extensions présentes uniquement dans ``errors_by_ext``
    (échec d'ajout sans fichier manquant comptabilisé). Chaîne vide si aucun
    format n'est ignoré ou en erreur.
    """
    counts = summary.get("ignored_counts_by_ext") or {}
    errors = summary.get("errors_by_ext") or {}
    counts_map = counts if isinstance(counts, Mapping) else {}
    errors_map = errors if isinstance(errors, Mapping) else {}
    parts: list[str] = []
    seen: set[str] = set()
    for ext, count in counts_map.items():
        seen.add(ext)
        err = errors_map.get(ext)
        parts.append(f"{ext} : {count} ({err})" if err else f"{ext} : {count}")
    for ext, err in errors_map.items():
        if ext in seen or not err:
            continue
        parts.append(f"{ext} : erreur ({err})")
    return ", ".join(parts)


# ---------------------------------------------------------------------------
# Lancement.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MetashapeResult:
    """Résultat d'une action Metashape (signal ``metashape_finished``).

    ``has_warnings`` signale un import partiel ; ``ignored_files`` liste
    les noms de fichiers ignorés et ``unsupported_formats`` résume les
    formats non pris en charge (import partiel uniquement).
    ``ignored_counts_by_ext`` et ``errors_by_ext`` conservent les compteurs
    par extension et les erreurs d'import structurées.
    """

    success: bool
    message: str
    psx_path: Path | None = None
    imported_count: int | None = None
    requested_count: int | None = None
    ignored_files: tuple[str, ...] = ()
    has_warnings: bool = False
    unsupported_formats: str = ""
    ignored_counts_by_ext: tuple[tuple[str, int], ...] = ()
    errors_by_ext: tuple[tuple[str, str], ...] = ()


def _append_import_log(source: Path, config: Mapping[str, object], text: str) -> Path:
    """Ajoute ``text`` au journal d'import, sous un séparateur horodaté.

    Crée ``prep_dir`` si besoin ; retourne le chemin du journal.
    """
    prep_dir = _resolve_prep_dir(source, config)
    prep_dir.mkdir(parents=True, exist_ok=True)
    log_path = safe_dataset_path(
        source, (prep_dir / IMPORT_LOG_NAME).relative_to(source)
    )
    separator = f"\n===== {datetime.now().astimezone().isoformat(timespec='seconds')} =====\n"
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(separator + text + "\n")
    return log_path


def _safe_append_import_log(
    source: Path, config: Mapping[str, object], text: str
) -> Path | None:
    """Écrit le journal d'import sans lever d'``OSError``."""
    try:
        return _append_import_log(source, config, text)
    except OSError as exc:
        LOGGER.warning("Impossible d'écrire le journal d'import Metashape : %s", exc)
        return None


def _creationflags_no_window() -> int:
    return subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def _decode_process_output(raw: str | bytes | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return raw


def _close_stdout_safely(process: subprocess.Popen[str]) -> None:
    if process.stdout is not None:
        try:
            process.stdout.close()
        except OSError:
            pass


def _is_unmocked_real_popen(process: object) -> bool:
    """Vrai uniquement pour un ``subprocess.Popen`` réel non monkeypatché."""
    if type(process) is not subprocess.Popen:
        return False
    if "communicate" in getattr(process, "__dict__", {}):
        return False
    comm = getattr(type(process), "communicate", None)
    if comm is not _ORIGINAL_POPEN_COMMUNICATE:
        return False
    return isinstance(getattr(process, "stdout", None), io.TextIOBase)


def _format_headless_result(returncode: int | None, output_text: str) -> tuple[bool, str, str]:
    if returncode != 0:
        clean_output, marker_line = _split_summary_marker(output_text)
        short_clean = clean_output[:300]
        short_message = f"code retour {returncode} : {short_clean}"
        full_message = f"code retour {returncode} : {clean_output}"
        if marker_line:
            short_message = f"{short_message}\n{marker_line}"
            full_message = f"{full_message}\n{marker_line}"
        return False, short_message, full_message
    stripped = output_text.strip()
    return True, stripped, stripped


def _run_real_popen_with_timeout(
    process: subprocess.Popen[str], timeout_seconds: float
) -> tuple[bool, str, str]:
    """Exécute un ``Popen`` réel sans deadlock sur pipe maintenu par un enfant."""
    chunks: list[str] = []
    chunks_lock = threading.Lock()

    def _drain_stdout() -> None:
        stdout = process.stdout
        if stdout is None:
            return
        try:
            for line in iter(stdout.readline, ""):
                with chunks_lock:
                    chunks.append(line)
        except (OSError, ValueError):
            pass
        finally:
            try:
                stdout.close()
            except OSError:
                pass

    reader = threading.Thread(target=_drain_stdout, daemon=True)
    reader.start()

    timed_out = False
    try:
        process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        LOGGER.error(
            "Timeout headless Metashape (%.0f s) : arrêt du processus", timeout_seconds
        )
        process.terminate()
        try:
            process.wait(timeout=KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=KILL_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                pass

    reader.join(timeout=1.0 if timed_out else KILL_GRACE_SECONDS)
    if reader.is_alive():
        LOGGER.warning(
            "Sortie de Metashape maintenue ouverte par un processus enfant "
            "(exécutable terminé avec le code %s) : fermeture du lecteur",
            process.returncode,
        )
        _close_stdout_safely(process)

    with chunks_lock:
        output_text = "".join(chunks)

    if timed_out:
        timeout_msg = f"timeout : la création du projet a dépassé {timeout_seconds:.0f} s"
        full_log = (
            f"{timeout_msg}\n{output_text.strip()}" if output_text.strip() else timeout_msg
        )
        return False, timeout_msg, full_log

    return _format_headless_result(process.returncode, output_text)


def _execute_headless(
    executable: Path,
    script_path: Path,
    timeout_seconds: float,
    cwd: Path | None = None,
    *,
    process_stopped: Callable[[bool], None] | None = None,
) -> tuple[bool, str, str]:
    """Exécute ``metashape.exe -r <script>`` avec timeout et sortie complète.

    Retourne ``(succès, sortie_ou_erreur_courte, sortie_complète_pour_journal)``.
    ``process_stopped`` reçoit l'état final réel de ``poll()`` et permet de
    refuser tout nettoyage si le processus survit au second timeout.
    """
    if isinstance(timeout_seconds, bool) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        timeout_seconds = 600.0
    exe = _resolve_executable_arg(executable)
    command = [str(exe), "-r", str(script_path)]
    if sys.platform.startswith("linux"):
        command += ["-platform", "offscreen"]
    try:
        process_env = os.environ.copy()
        process_env["PYTHONIOENCODING"] = "utf-8"
        process = subprocess.Popen(
            command,
            cwd=str(_abs_path(cwd)) if cwd is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_creationflags_no_window(),
            env=process_env,
        )
    except OSError as exc:
        err = f"impossible de lancer Metashape : {exc}"
        return False, err, err

    def notify_process_stopped() -> None:
        if process_stopped is not None:
            process_stopped(process.poll() is not None)

    if _is_unmocked_real_popen(process):
        result = _run_real_popen_with_timeout(process, timeout_seconds)
        notify_process_stopped()
        return result

    output_text = ""
    try:
        stdout_data, _ = process.communicate(timeout=timeout_seconds)
        output_text = _decode_process_output(stdout_data)
    except subprocess.TimeoutExpired as first_exc:
        partial = _decode_process_output(first_exc.output)
        if process.poll() is not None:
            LOGGER.warning(
                "Sortie de Metashape maintenue ouverte par un processus enfant "
                "(exécutable terminé avec le code %s)",
                process.returncode,
            )
            try:
                more_data, _ = process.communicate(timeout=KILL_GRACE_SECONDS)
                output_text = _decode_process_output(more_data)
            except subprocess.TimeoutExpired as second_exc:
                output_text = _decode_process_output(second_exc.output) or partial
                _close_stdout_safely(process)
        else:
            LOGGER.error(
                "Timeout headless Metashape (%.0f s) : arrêt du processus", timeout_seconds
            )
            process.terminate()
            try:
                process.wait(timeout=KILL_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=KILL_GRACE_SECONDS)
                except subprocess.TimeoutExpired:
                    pass
            try:
                drained, _ = process.communicate(timeout=1.0)
                output_text = _decode_process_output(drained) or partial
            except subprocess.TimeoutExpired as drain_exc:
                output_text = _decode_process_output(drain_exc.output) or partial
                _close_stdout_safely(process)
            timeout_msg = (
                f"timeout : la création du projet a dépassé {timeout_seconds:.0f} s"
            )
            full_log = (
                f"{timeout_msg}\n{output_text.strip()}" if output_text.strip() else timeout_msg
            )
            notify_process_stopped()
            return False, timeout_msg, full_log

    notify_process_stopped()
    return _format_headless_result(process.returncode, output_text)


def _run_headless(
    executable: Path,
    script_path: Path,
    timeout_seconds: float,
    cwd: Path | None = None,
) -> tuple[bool, str]:
    """Exécute ``metashape.exe -r <script>`` avec un timeout.

    Retourne ``(succès, sortie ou message d'erreur)``. Sous Linux,
    ajoute ``-platform offscreen`` ; fusionne ``stdout`` et ``stderr``
    en UTF-8 (``errors="replace"``). Si le code retour est non nul, la
    sortie hors marqueur est tronquée à 300 caractères en conservant la
    ligne de résumé.
    """
    success, short_output, _full_output = _execute_headless(
        executable, script_path, timeout_seconds, cwd=cwd
    )
    return success, short_output


_DEFAULT_RUN_HEADLESS = _run_headless


def _path_identity(path: Path) -> tuple[int, int, int, int] | None:
    """Identité physique et temporelle d'un artefact, sans suivre de lien."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _cleanup_created_artifacts(
    psx_path: Path,
    keep_files_dir: bool = False,
    source: Path | None = None,
    *,
    psx_preexisted: bool = False,
    owned_identities: Mapping[Path, tuple[int, int, int, int] | None] | None = None,
) -> None:
    """Nettoie uniquement les artefacts présumés du run, sans substitution."""
    abs_psx = _abs_path(psx_path)
    anchor = _abs_path(source) if source is not None else abs_psx.parent
    resolved_source = anchor.resolve()
    files_dir = abs_psx.with_name(abs_psx.stem + ".files")

    for target in (abs_psx, files_dir):
        if (keep_files_dir and target == files_dir) or (psx_preexisted and target == abs_psx):
            LOGGER.warning("Artefact préexistant conservé : %s", target)
            continue
        if owned_identities is not None and _path_identity(target) != owned_identities.get(target):
            LOGGER.error("Artefact absent du run ou substitué, nettoyage refusé : %s", target)
            continue
        try:
            if target.parent.resolve() != resolved_source:
                LOGGER.error("Nettoyage refusé hors du dossier source : %s", target)
                continue
        except OSError as exc:
            LOGGER.error("Nettoyage impossible de %s : %s", target, exc)
            continue
        try:
            if target.is_symlink():
                LOGGER.error("Lien d'origine incertaine, nettoyage refusé : %s", target)
                continue
            if target.is_dir():
                shutil.rmtree(target)
                LOGGER.info("Nettoyage (créé par cette exécution) : %s", target)
            elif os.path.lexists(target):
                target.unlink()
                LOGGER.info("Nettoyage (créé par cette exécution) : %s", target)
        except OSError as exc:
            LOGGER.error("Nettoyage impossible de %s : %s", target, exc)


# ---------------------------------------------------------------------------
# Suivi des projets ouverts dans Metashape par l'application.
# ---------------------------------------------------------------------------

#: Processus Metashape lancés par l'application, par projet (clé =
#: chemin normalisé).
_LAUNCHED: dict[str, subprocess.Popen] = {}
_PENDING_LAUNCHES: set[str] = set()
_LAUNCHED_LOCK = threading.Lock()
_CREATION_LOCKS: dict[str, threading.Lock] = {}
_CREATION_LOCKS_GUARD = threading.Lock()


def _project_key(psx_path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(psx_path)))


def _project_creation_lock(psx_path: Path) -> threading.Lock:
    key = _project_key(psx_path)
    with _CREATION_LOCKS_GUARD:
        lock = _CREATION_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CREATION_LOCKS[key] = lock
        return lock


def _try_begin_launch(psx_path: Path) -> bool:
    """Réserve exclusivement le lancement d'une instance GUI pour ``psx_path``."""
    key = _project_key(psx_path)
    with _LAUNCHED_LOCK:
        if key in _PENDING_LAUNCHES:
            return False
        process = _LAUNCHED.get(key)
        if process is not None:
            if process.poll() is None:
                return False
            del _LAUNCHED[key]
        _PENDING_LAUNCHES.add(key)
        return True


def _finish_launch(psx_path: Path, process: subprocess.Popen | None) -> None:
    key = _project_key(psx_path)
    with _LAUNCHED_LOCK:
        _PENDING_LAUNCHES.discard(key)
        if process is not None:
            _LAUNCHED[key] = process


def is_project_open(psx_path: Path) -> bool:
    """Vrai si Metashape, lancé par l'application sur ce projet, tourne."""
    key = _project_key(psx_path)
    with _LAUNCHED_LOCK:
        if key in _PENDING_LAUNCHES:
            return True
        process = _LAUNCHED.get(key)
        if process is None:
            return False
        if process.poll() is None:
            return True
        del _LAUNCHED[key]
        return False


def _validate_create_preconditions(
    source: Path,
    config: Mapping[str, object],
    executable: Path,
    dataset_name: str,
) -> tuple[Path | None, Path | None, MetashapeResult | None]:
    """Vérifie les préconditions avant toute écriture disque."""
    try:
        psx_path, files_dir = _safe_project_paths(source, dataset_name)
    except ValueError as exc:
        return None, None, MetashapeResult(False, str(exc), None)

    if os.path.lexists(psx_path):
        return psx_path, files_dir, MetashapeResult(
            False,
            "Un projet existe déjà. Utilisez « Ouvrir un projet existant », ou "
            "renommez ou déplacez le fichier .psx.",
            psx_path,
        )
    if os.path.lexists(files_dir):
        return psx_path, files_dir, MetashapeResult(
            False,
            f"Le dossier {files_dir.name} existe sans projet {psx_path.name} "
            "correspondant. Renommez-le, déplacez-le ou choisissez un autre "
            "nom de dataset. Aucun archivage automatique n'est effectué.",
            psx_path,
        )
    running = is_metashape_running()
    if running is None:
        return psx_path, files_dir, MetashapeResult(
            False,
            "Impossible de vérifier si une instance Metashape est ouverte. "
            "Vérifiez manuellement qu'aucune instance Metashape n'est ouverte, "
            "puis réessayez.",
            psx_path,
        )
    if running:
        return psx_path, files_dir, MetashapeResult(
            False,
            "Une instance de Metashape est déjà ouverte : fermez-la puis réessayez "
            "(risque d'écriture concurrente pendant la phase headless).",
            psx_path,
        )

    installation = _installation_context(executable, config)
    if not installation.can_create_project:
        return psx_path, files_dir, MetashapeResult(
            False,
            "L'édition Standard de Metashape ne permet pas la création automatique "
            "de projet.",
            psx_path,
        )
    if installation.edition is MetashapeEdition.UNKNOWN:
        LOGGER.warning(
            "Édition de Metashape inconnue pour %s : la création de projet reste "
            "active avec un avertissement.",
            executable,
        )
    if installation.version_tuple and installation.version_tuple[0] < 2:
        LOGGER.warning(
            "Metashape %s détecté : le script d'import cible l'API 2.x, "
            "il peut ne pas fonctionner",
            installation.version,
        )
    return psx_path, files_dir, None


def _headless_timeout_seconds(config: Mapping[str, object] | None) -> float:
    raw = _section(config, "metashape").get("headless_timeout_seconds", 600)
    if isinstance(raw, bool):
        LOGGER.warning("Timeout headless booléen ignoré (%r), repli sur 600 s", raw)
        return 600.0
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        LOGGER.warning("Timeout headless invalide (%r), repli sur 600 s", raw)
        return 600.0
    if not math.isfinite(value) or value <= 0:
        LOGGER.warning("Timeout headless hors plage (%r), repli sur 600 s", raw)
        return 600.0
    return value


def _compute_ignored_total(
    summary: Mapping[str, Any] | None,
    requested_count: int,
    imported_count: int | None,
) -> int:
    if isinstance(summary, Mapping):
        counts = summary.get("ignored_counts_by_ext")
        if isinstance(counts, Mapping) and counts:
            total = 0
            for raw_count in counts.values():
                val = _safe_int(raw_count, 0)
                if val is not None and val > 0:
                    total += val
            if total > 0:
                return total
    if imported_count is None:
        return 0
    return max(0, requested_count - imported_count)


def _build_create_success_result(
    *,
    psx_path: Path,
    imported_count: int | None,
    requested_count: int,
    ignored_files: tuple[str, ...],
    ext_summary: str,
    has_warnings: bool,
    log_path: Path | None,
    gui_error: OSError | None,
    gui_already_open: bool = False,
    ignored_total: int | None = None,
    discarded_count: int = 0,
    ignored_counts_by_ext: tuple[tuple[str, int], ...] = (),
    errors_by_ext: tuple[tuple[str, str], ...] = (),
) -> MetashapeResult:
    """Construit le ``MetashapeResult`` final d'une création réussie."""
    if not has_warnings:
        if gui_error is not None:
            msg = f"Projet créé ({psx_path}) mais l'ouverture graphique a échoué : {gui_error}"
        elif gui_already_open:
            msg = f"Projet créé ({psx_path}) ; Metashape est déjà ouvert sur ce projet."
        else:
            msg = f"Projet créé et ouvert : {psx_path}"
        return MetashapeResult(
            True,
            msg,
            psx_path,
            imported_count=imported_count,
            requested_count=requested_count,
            ignored_counts_by_ext=ignored_counts_by_ext,
            errors_by_ext=errors_by_ext,
        )

    eff_ignored = (
        ignored_total
        if ignored_total is not None
        else max(0, requested_count - (imported_count or 0))
    )
    if imported_count is not None:
        head = (
            f"Projet créé avec avertissement : {imported_count}/{requested_count} "
            f"photographies importées ({eff_ignored} ignorée(s)"
        )
        if gui_error is None:
            head += " par Metashape"
        head += f") : {psx_path}"
    else:
        head = f"Projet créé avec avertissement ({eff_ignored} ignorée(s)) : {psx_path}"

    if gui_error is not None:
        head += f", mais l'ouverture graphique a échoué : {gui_error}"
    elif gui_already_open:
        head += " ; Metashape est déjà ouvert sur ce projet."

    lines = [head]
    if ext_summary:
        lines.append(f"Formats ignorés : {ext_summary}")
    if discarded_count > 0:
        lines.append(f"Destinations écartées avant import : {discarded_count}")
    if ignored_files:
        listed = ", ".join(ignored_files[:_MAX_IGNORED_DISPLAY])
        if len(ignored_files) > _MAX_IGNORED_DISPLAY:
            listed += f" … et {len(ignored_files) - _MAX_IGNORED_DISPLAY} autre(s)"
        lines.append(f"Fichiers ignorés : {listed}")
    if log_path is not None:
        lines.append(f"Détails consignés dans : {log_path}")
    return MetashapeResult(
        True,
        "\n".join(lines),
        psx_path,
        imported_count=imported_count,
        requested_count=requested_count,
        ignored_files=ignored_files,
        has_warnings=True,
        unsupported_formats=ext_summary,
        ignored_counts_by_ext=ignored_counts_by_ext,
        errors_by_ext=errors_by_ext,
    )


def create_and_open(
    source: Path,
    config: Mapping[str, object],
    executable: Path,
    dataset_name: str,
    progress: Callable[[str], None] | None = None,
) -> MetashapeResult:
    """« Créer et ouvrir dans Metashape » : import headless, puis GUI."""
    abs_source = _abs_path(source)
    exe = _resolve_executable_arg(executable)
    emit = progress or (lambda _label: None)

    try:
        candidate_psx, _ = _safe_project_paths(abs_source, dataset_name)
    except ValueError as exc:
        return MetashapeResult(False, str(exc), None)

    with _project_creation_lock(candidate_psx):
        psx_path, files_dir, refusal = _validate_create_preconditions(
            abs_source, config, exe, dataset_name
        )
        if refusal is not None or psx_path is None or files_dir is None:
            return refusal  # type: ignore[return-value]

        emit("Création du projet…")
        try:
            images, discarded = build_images_list(abs_source, config)
        except PreparationRefusedError as exc:
            return MetashapeResult(
                False,
                f"Journal de préparation illisible : {exc}",
                psx_path,
            )
        if not images:
            return MetashapeResult(
                False,
                "Aucune photographie conservée exploitable dans le dossier source. "
                "La préparation doit être effectuée avant la création du projet Metashape.",
                psx_path,
            )
        if discarded:
            LOGGER.warning("%d destination(s) écartée(s) de images.txt", discarded)

        try:
            artifacts = write_import_artifacts(abs_source, config, psx_path, images=images)
        except OSError as exc:
            return MetashapeResult(
                False,
                f"Impossible d'écrire les fichiers d'import dans _prep : {exc}",
                psx_path,
            )

        emit(f"Import de {artifacts.image_count} photographies…")
        psx_preexisted = os.path.lexists(psx_path)
        files_dir_preexisted = os.path.lexists(files_dir)
        timeout_seconds = _headless_timeout_seconds(config)
        headless_stopped = True

        def note_process_stopped(stopped: bool) -> None:
            nonlocal headless_stopped
            headless_stopped = stopped

        if _run_headless is not _DEFAULT_RUN_HEADLESS:
            success, raw_short = _run_headless(
                exe, artifacts.script_path, timeout_seconds, cwd=abs_source
            )
            raw_full = raw_short
        else:
            success, raw_short, raw_full = _execute_headless(
                exe,
                artifacts.script_path,
                timeout_seconds,
                cwd=abs_source,
                process_stopped=note_process_stopped,
            )

        owned_identities = {
            psx_path: _path_identity(psx_path),
            files_dir: _path_identity(files_dir),
        }
        short_output, summary = _parse_import_summary(raw_short)
        full_output, full_summary = _parse_import_summary(raw_full)
        if summary is None:
            summary = full_summary

        log_path = _safe_append_import_log(
            abs_source,
            config,
            f"$ {exe.name} -r {artifacts.script_path.name}\n{full_output or '(aucune sortie)'}",
        )

        imported_count: int | None = None
        base_requested = artifacts.image_count
        ignored_files: tuple[str, ...] = ()
        ext_summary = ""
        errors_by_ext: Mapping[str, Any] = {}
        ignored_counts_by_ext: tuple[tuple[str, int], ...] = ()
        errors_pairs: tuple[tuple[str, str], ...] = ()
        if summary is not None:
            imported_count = _safe_int(summary.get("imported"), 0)
            parsed_req = _safe_int(summary.get("requested"), artifacts.image_count)
            base_requested = (
                parsed_req if parsed_req is not None else artifacts.image_count
            )
            raw_ignored = summary.get("ignored_files") or ()
            if isinstance(raw_ignored, list):
                ignored_files = tuple(str(name) for name in raw_ignored)
            raw_counts = summary.get("ignored_counts_by_ext")
            if isinstance(raw_counts, Mapping):
                counts: list[tuple[str, int]] = []
                for ext, raw_count in raw_counts.items():
                    count = _safe_int(raw_count, 0)
                    if count is not None and count > 0:
                        counts.append((str(ext), count))
                ignored_counts_by_ext = tuple(counts)
            raw_errors = summary.get("errors_by_ext")
            if isinstance(raw_errors, Mapping):
                errors_by_ext = raw_errors
                errors_pairs = tuple(
                    (str(ext), str(err))
                    for ext, err in raw_errors.items()
                    if err is not None and str(err).strip()
                )
            ext_summary = _format_ignored_extensions(summary)
        requested_count = base_requested + discarded

        if not success or not psx_path.is_file() or imported_count == 0:
            uncertain_psx = not success and psx_path.is_file() and imported_count != 0
            if not headless_stopped:
                LOGGER.error(
                    "Processus Metashape encore actif : nettoyage des artefacts refusé"
                )
            elif uncertain_psx:
                LOGGER.warning(
                    "État post-sauvegarde incertain : projet %s conservé", psx_path
                )
            else:
                _cleanup_created_artifacts(
                    psx_path,
                    keep_files_dir=files_dir_preexisted,
                    source=abs_source,
                    psx_preexisted=psx_preexisted,
                    owned_identities=owned_identities,
                )
            if imported_count == 0:
                detail = (
                    f"Aucune des {requested_count} photographie(s) préparée(s) n'est "
                    "prise en charge par cette installation de Metashape"
                )
                if ext_summary:
                    detail += f" ({ext_summary})"
                detail += "."
            else:
                if full_output and len(full_output) > 400:
                    detail = f"{full_output[:180]}\n…\n{full_output[-220:]}"
                else:
                    detail = short_output or full_output or "erreur inconnue"
            if discarded:
                detail += (
                    f"\n{discarded} destination(s) écartée(s) avant import."
                )
            if not headless_stopped:
                detail += "\nprocessus encore actif : artefacts conservés."
            elif uncertain_psx:
                detail += "\nProjet existant conservé : état post-sauvegarde incertain."
            log_hint = (
                f"Sortie complète de Metashape consignée dans : {log_path}"
                if log_path is not None
                else "Journal d'import indisponible (erreur d'écriture)."
            )
            return MetashapeResult(
                False,
                f"Échec de la création du projet : {detail}\n{log_hint}",
                psx_path,
                imported_count=imported_count,
                requested_count=requested_count,
                ignored_files=ignored_files,
                ignored_counts_by_ext=ignored_counts_by_ext,
                errors_by_ext=errors_pairs,
            )

        ignored_total = (
            _compute_ignored_total(summary, base_requested, imported_count)
            + discarded
        )
        has_warnings = (
            bool(ext_summary)
            or bool(errors_by_ext)
            or discarded > 0
            or (imported_count is not None and imported_count < requested_count)
        )
        if has_warnings:
            LOGGER.warning(
                "Import Metashape partiel : %s / %d photographies importées (%s)",
                imported_count,
                requested_count,
                ext_summary or f"{ignored_total} ignorée(s)",
            )
        else:
            _cleanup_import_artifacts(artifacts)

        emit("Ouverture de Metashape…")
        gui_error: OSError | None = None
        gui_already_open = False
        if _try_begin_launch(psx_path):
            process: subprocess.Popen | None = None
            try:
                process = subprocess.Popen([str(exe), str(psx_path)], cwd=str(abs_source))
            except OSError as exc:
                gui_error = exc
            finally:
                _finish_launch(psx_path, process)
        else:
            gui_already_open = True

        return _build_create_success_result(
            psx_path=psx_path,
            imported_count=imported_count,
            requested_count=requested_count,
            ignored_files=ignored_files,
            ext_summary=ext_summary,
            has_warnings=has_warnings,
            log_path=log_path,
            gui_error=gui_error,
            gui_already_open=gui_already_open,
            ignored_total=ignored_total,
            discarded_count=discarded,
            ignored_counts_by_ext=ignored_counts_by_ext,
            errors_by_ext=errors_pairs,
        )


def open_existing(
    psx_path: Path, executable: Path, config: Mapping[str, object] | None = None
) -> MetashapeResult:
    """« Ouvrir un projet existant » : lancement graphique seul."""
    abs_psx = _abs_path(psx_path)
    if not abs_psx.is_file():
        return MetashapeResult(
            False,
            "Le projet n'existe pas : utilisez « Créer et ouvrir dans Metashape ».",
            abs_psx,
        )
    if not _try_begin_launch(abs_psx):
        return MetashapeResult(
            True, f"Metashape est déjà ouvert sur ce projet : {abs_psx}", abs_psx
        )
    process: subprocess.Popen | None = None
    try:
        exe = _resolve_executable_arg(executable)
        process = subprocess.Popen(
            [str(exe), str(abs_psx)], cwd=str(abs_psx.parent)
        )
    except OSError as exc:
        return MetashapeResult(
            False, f"Impossible de lancer Metashape : {exc}", abs_psx
        )
    finally:
        _finish_launch(abs_psx, process)
    return MetashapeResult(True, f"Projet ouvert : {abs_psx}", abs_psx)


def find_project(source: Path, dataset_name: str) -> Path:
    """Chemin ``.psx`` du projet, sans vérifier son existence sur disque."""
    safe_name = _validate_dataset_name(dataset_name)
    abs_source = _abs_path(source)
    resolved_source = abs_source.resolve()
    psx_abs = abs_source / f"{safe_name}.psx"
    if psx_abs.resolve().parent != resolved_source:
        raise ValueError(f"Chemin de projet hors du dossier source : {psx_abs}")
    return Path(source) / f"{safe_name}.psx"