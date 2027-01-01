"""Invariants d'architecture (``AGENTS.md``) vérifiés par analyse AST statique.

Analyse les sources de production sans les importer ni lancer Qt : couches non
GUI sans PySide6 ni ``gui.*`` (imports locaux compris), modules ``gui/`` sans Qt
et sous-ensemble sans import ``gui.*``, ``rules/`` pur (zéro I/O disque, réseau,
lecteur ou service), ``readers/`` sans ``rules/``, ``results_view`` sans
``timeline_view``.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NON_GUI_LAYERS = ("config", "core", "readers", "rules", "services")
QT_FREE_GUI_MODULES = (
    "gui/gps_projection.py", "gui/photo_detail.py", "gui/preparation_errors.py",
    "gui/report_precompute.py", "gui/session.py", "gui/source_artifacts.py",
    "gui/time_range.py", "gui/workflow_state.py",
)
SELF_CONTAINED_GUI_MODULES = (
    "gui/session.py", "gui/source_artifacts.py", "gui/workflow_state.py",
)
RULES_FORBIDDEN_IMPORT_ROOTS = frozenset({
    "PySide6", "gui", "http", "readers", "requests", "services", "shutil",
    "socket", "subprocess", "tempfile", "urllib",
})
RULES_FORBIDDEN_CALLS = frozenset({
    "open", "os.open", "os.rename", "os.replace", "os.remove", "os.unlink",
    "os.listdir", "os.scandir", "os.stat", "os.lstat", "os.makedirs",
})
RULES_FORBIDDEN_PATH_METHODS = frozenset({
    "read_text", "read_bytes", "write_text", "write_bytes", "unlink",
    "mkdir", "iterdir", "glob", "rglob",
})


def _iter_python_files(root: Path) -> list[Path]:
    """Fichiers ``.py`` sous ``root``, hors ``__pycache__``, triés."""
    return sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imported_modules(path: Path, tree: ast.Module) -> list[tuple[str, int]]:
    """``(module, ligne)`` pour chaque import, y compris locaux et relatifs."""
    imported: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend((alias.name, node.lineno) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            parts: list[str] = []
            if node.level > 0:
                package = path.relative_to(ROOT).with_suffix("").parts[:-1]
                parts = list(package[: max(len(package) - (node.level - 1), 0)])
            if node.module:
                parts.append(node.module)
            base = ".".join(parts)
            if base:
                imported.append((base, node.lineno))
            imported.extend(
                (f"{base}.{alias.name}" if base else alias.name, node.lineno)
                for alias in node.names
            )
    return imported


def _import_violations(files: list[Path], forbidden_roots: frozenset[str]) -> list[str]:
    violations: list[str] = []
    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        for module, lineno in _imported_modules(path, _parse(path)):
            if module.split(".")[0] in forbidden_roots:
                violations.append(f"{rel}:{lineno} -> import interdit {module!r}")
    return violations


def _dotted_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else None
    return None


def _rules_call_violations(path: Path, tree: ast.Module) -> list[str]:
    rel = path.relative_to(ROOT).as_posix()
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            dotted = _dotted_name(node.func)
            attr = node.func.attr if isinstance(node.func, ast.Attribute) else None
            if dotted in RULES_FORBIDDEN_CALLS or attr in RULES_FORBIDDEN_PATH_METHODS:
                found.append(f"{rel}:{node.lineno} -> appel interdit {dotted or attr}()")
    return found


def test_non_gui_layers_import_neither_qt_nor_gui() -> None:
    files = [p for layer in NON_GUI_LAYERS for p in _iter_python_files(ROOT / layer)]
    violations = _import_violations(files, frozenset({"PySide6", "gui"}))
    assert not violations, "\n".join(violations)


def test_qt_free_gui_modules_do_not_import_pyside6() -> None:
    files = [ROOT / rel for rel in QT_FREE_GUI_MODULES]
    violations = _import_violations(files, frozenset({"PySide6"}))
    assert not violations, "\n".join(violations)


def test_self_contained_gui_modules_do_not_import_gui_package() -> None:
    files = [ROOT / rel for rel in SELF_CONTAINED_GUI_MODULES]
    violations = _import_violations(files, frozenset({"gui"}))
    assert not violations, "\n".join(violations)


def test_rules_package_is_pure() -> None:
    files = _iter_python_files(ROOT / "rules")
    violations = _import_violations(files, RULES_FORBIDDEN_IMPORT_ROOTS)
    for path in files:
        violations.extend(_rules_call_violations(path, _parse(path)))
    assert not violations, "\n".join(violations)


def test_readers_never_import_rules_package() -> None:
    files = _iter_python_files(ROOT / "readers")
    violations = _import_violations(files, frozenset({"rules"}))
    assert not violations, "\n".join(violations)


def test_results_view_never_imports_timeline_view() -> None:
    path = ROOT / "gui" / "results_view.py"
    violations = [
        f"gui/results_view.py:{lineno} -> import interdit {module!r}"
        for module, lineno in _imported_modules(path, _parse(path))
        if module == "gui.timeline_view" or module.startswith("gui.timeline_view.")
    ]
    assert not violations, "\n".join(violations)
