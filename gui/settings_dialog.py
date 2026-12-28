"""Boîte de dialogue des paramètres.

Les clés techniques ``reject_if_rejected_exists`` et ``reject_if_prep_dir_exists``
ne sont pas exposées (échappatoire de test uniquement).
"""
from __future__ import annotations

import copy
import html
import math
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from config import deep_merge, default_config, validate_config
from core import APP_VERSION
from core.exceptions import ConfigError
from core.immutable import to_plain
from gui import ACCENT_SOFT, MUTED

#: Champs d'analyse : (section, clé, libellé, type, mini, maxi, décimales).
_ANALYSIS_FIELDS: tuple[tuple[str, str, str, str, float, float, int], ...] = (
    ("analysis", "aperture_warning_from", "Ouverture d'avertissement (f/)", "double", 1.0, 64.0, 1),
    ("analysis", "high_iso_warning_from", "ISO d'avertissement", "int", 50, 1_000_000, 0),
    ("analysis", "burst_interval_seconds", "Intervalle de rafale (s)", "double", 0.01, 3600, 2),
    ("analysis", "burst_min_length", "Longueur minimale d'une rafale", "int", 2, 100, 0),
    ("analysis", "focal_group_rounding_mm", "Arrondi des groupes de focale (mm)", "double", 0.01, 10, 2),
    ("analysis", "slow_shutter_min_s", "Vitesse lente minimale (s)", "double", 0.001, 60, 4),
    ("analysis", "slow_shutter_factor", "Facteur de vitesse lente (×médiane)", "double", 1.0, 100, 1),
    ("analysis", "slow_shutter_min_sample", "Échantillon minimal (vitesse lente)", "int", 1, 10_000, 0),
    ("analysis", "regularity_run_min_length", "Longueur minimale d'un run régulier", "int", 2, 1000, 0),
    ("analysis", "regularity_tolerance_ratio", "Tolérance de régularité", "double", 0.01, 2, 2),
    ("analysis", "regularity_break_factor", "Facteur de rupture (×Δt réf)", "double", 1.0, 100, 1),
    ("analysis", "regularity_significant_coverage", "Couverture significative", "double", 0.01, 1.0, 2),
    ("analysis", "max_image_pixels", "Limite de pixels Pillow", "int", 1_000, 1_000_000_000, 0),
    ("analysis", "max_decode_memory_mb", "Budget mémoire de décodage (Mo)", "int", 64, 65536, 0),
    ("analysis", "read_check_mode", "Contrôle de lecture", "choice:full,header", 0, 0, 0),
)

_ANALYSIS_STEPS: dict[str, float] = {
    "aperture_warning_from": 0.5,
    "burst_interval_seconds": 0.1,
    "focal_group_rounding_mm": 0.05,
    "slow_shutter_min_s": 0.001,
    "slow_shutter_factor": 0.5,
    "regularity_tolerance_ratio": 0.05,
    "regularity_break_factor": 0.5,
    "regularity_significant_coverage": 0.05,
}

_ANALYSIS_TOOLTIPS: dict[str, str] = {
    "read_check_mode": (
        "full : décode chaque image en mémoire (détecte les fichiers tronqués). "
        "header : contrôle l'en-tête uniquement (plus rapide)."
    ),
    "max_image_pixels": (
        "Seuil anti-bombe de décompression Pillow (entre 1 000 et 1 000 000 000 px ; "
        "null dans settings.json pour désactiver)."
    ),
}

_HTML_TABLE_ROWS_MIN = 50
_HTML_TABLE_ROWS_MAX = 100_000
_EXIFTOOL_TIMEOUT_MIN = 5.0
_EXIFTOOL_TIMEOUT_MAX = 3600.0
_EXIFTOOL_TIMEOUT_STEP = 5.0

_ABOUT_SEPARATOR_COLOR = "#4b5563"
_APP_NAME = "Photogrammetry Dataset Analyser"
_APP_AUTHOR = "Hocine Dahmani"
_APP_COPYRIGHT_YEAR = 2026
_APP_LICENSE = "Apache 2.0"
_APP_LICENSE_URL = "https://www.apache.org/licenses/LICENSE-2.0"
_APP_GITHUB_URL = "https://github.com/Hocine-d/photogrammetry-dataset-analyser"


def _merge_with_defaults(config: Mapping[str, Any]) -> dict[str, Any]:
    defaults = default_config()
    plain = to_plain(config)
    if not isinstance(plain, Mapping):
        return defaults
    merged = deep_merge(defaults, plain)
    for section, default_section in defaults.items():
        if isinstance(default_section, dict) and not isinstance(merged.get(section), dict):
            merged[section] = copy.deepcopy(default_section)
    return merged


def _coerce_int_clamped(raw: Any, fallback: int, minimum: int, maximum: int) -> tuple[int, bool]:
    if isinstance(raw, bool):
        return max(minimum, min(maximum, fallback)), True
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return max(minimum, min(maximum, fallback)), True
    clamped = max(minimum, min(maximum, parsed))
    return clamped, clamped != parsed


def _coerce_float_clamped(
    raw: Any, fallback: float, minimum: float, maximum: float
) -> tuple[float, bool]:
    if isinstance(raw, bool):
        return max(minimum, min(maximum, fallback)), True
    try:
        parsed = float(raw)
    except (TypeError, ValueError):
        return max(minimum, min(maximum, fallback)), True
    if not math.isfinite(parsed):
        return max(minimum, min(maximum, fallback)), True
    clamped = max(minimum, min(maximum, parsed))
    return clamped, clamped != parsed


class SettingsDialog(QDialog):
    """Paramètres d'analyse, préparation, rapports, Metashape, ExifTool et À propos."""

    def __init__(self, config: Mapping[str, Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Paramètres")
        self.resize(620, 640)
        defaults = default_config()
        self._config: dict[str, Any] = _merge_with_defaults(config)
        self._widgets: dict[tuple[str, str], Any] = {}
        self._dirty: set[tuple[str, str]] = set()

        layout = QVBoxLayout(self)
        tabs = QTabWidget()
        layout.addWidget(tabs)

        analysis_scroll = self._build_analysis_tab(defaults)
        tabs.addTab(analysis_scroll, "Analyse")

        prep_tab = self._build_preparation_tab(defaults)
        # "&&" affiche un "&" : seul, il définirait un mnémonique Qt.
        tabs.addTab(prep_tab, "Préparation && rapports")

        soft_tab = self._build_software_tab(defaults)
        tabs.addTab(soft_tab, "Logiciels externes")

        about_tab = self._build_about_tab()
        tabs.addTab(about_tab, "À propos")

        self._connect_dirty_tracking()

        self._error_label = QLabel("")
        self._error_label.setWordWrap(True)
        self._error_label.setStyleSheet("color: #ef4444;")
        self._error_label.hide()
        layout.addWidget(self._error_label)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _build_analysis_tab(self, defaults: Mapping[str, Any]) -> QScrollArea:
        analysis_tab = QWidget()
        analysis_form = QFormLayout(analysis_tab)
        analysis_form.setContentsMargins(16, 16, 16, 16)
        for section, key, label, kind, minimum, maximum, decimals in _ANALYSIS_FIELDS:
            raw_value = self._config[section].get(key, defaults[section][key])
            fallback = defaults[section][key]
            widget: Any
            if kind.startswith("choice:"):
                widget = QComboBox()
                for option in kind.split(":", 1)[1].split(","):
                    widget.addItem(option, option)
                index = widget.findData(raw_value)
                widget.setCurrentIndex(index if index >= 0 else 0)
            elif kind == "int":
                widget = QSpinBox()
                min_i, max_i = int(minimum), int(maximum)
                widget.setRange(min_i, max_i)
                default_i = int(fallback) if fallback is not None else min_i
                shown, _adjusted = _coerce_int_clamped(raw_value, default_i, min_i, max_i)
                widget.setValue(shown)
            elif kind == "double":
                widget = QDoubleSpinBox()
                min_f, max_f = float(minimum), float(maximum)
                widget.setRange(min_f, max_f)
                widget.setDecimals(decimals)
                step = _ANALYSIS_STEPS.get(
                    key,
                    10.0 ** (-min(decimals, 3)) if decimals > 0 else 1.0,
                )
                widget.setSingleStep(step)
                shown_f, _ = _coerce_float_clamped(
                    raw_value, float(fallback), min_f, max_f
                )
                widget.setValue(shown_f)
            else:
                raise ValueError(f"Type de champ d'analyse inconnu : {kind!r}")

            tooltip = _ANALYSIS_TOOLTIPS.get(key)
            if tooltip:
                widget.setToolTip(tooltip)
            analysis_form.addRow(label, widget)
            self._widgets[(section, key)] = widget

        detect = bool(self._config["analysis"].get("detect_exact_duplicates", True))
        self._duplicates = QCheckBox("Détecter les doublons binaires exacts")
        self._duplicates.setChecked(detect)
        analysis_form.addRow(self._duplicates)
        self._widgets[("analysis", "detect_exact_duplicates")] = self._duplicates

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(analysis_tab)
        return scroll

    def _build_preparation_tab(self, defaults: Mapping[str, Any]) -> QWidget:
        prep_tab = QWidget()
        prep_form = QFormLayout(prep_tab)
        prep_form.setContentsMargins(16, 16, 16, 16)

        integrity = QComboBox()
        integrity.addItem("Partiel (taille + mtime_ns + empreinte ≤ 8 Ko)", "partial")
        integrity.addItem("Renforcé (ajoute le SHA-256 complet)", "full")
        mode = self._config["preparation"].get(
            "integrity_mode", defaults["preparation"]["integrity_mode"]
        )
        index = integrity.findData(mode)
        integrity.setCurrentIndex(index if index >= 0 else 0)
        prep_form.addRow("Mode d'intégrité de la préparation :", integrity)
        self._widgets[("preparation", "integrity_mode")] = integrity

        report_rows = QSpinBox()
        report_rows.setRange(_HTML_TABLE_ROWS_MIN, _HTML_TABLE_ROWS_MAX)
        raw_rows = self._config["report"].get(
            "html_table_max_rows", defaults["report"]["html_table_max_rows"]
        )
        shown_rows, _ = _coerce_int_clamped(
            raw_rows,
            int(defaults["report"]["html_table_max_rows"]),
            _HTML_TABLE_ROWS_MIN,
            _HTML_TABLE_ROWS_MAX,
        )
        report_rows.setValue(shown_rows)
        prep_form.addRow("Lignes maximales de la table HTML :", report_rows)
        self._widgets[("report", "html_table_max_rows")] = report_rows
        return prep_tab

    def _build_software_tab(self, defaults: Mapping[str, Any]) -> QWidget:
        soft_tab = QWidget()
        soft_form = QFormLayout(soft_tab)
        soft_form.setContentsMargins(16, 16, 16, 16)

        metashape_row = QHBoxLayout()
        metashape_path = QLineEdit(str(self._config["metashape"].get("executable_path") or ""))
        metashape_path.setPlaceholderText("(détection automatique)")
        browse = QPushButton("Parcourir…")
        browse.clicked.connect(lambda: self._browse_executable(metashape_path))
        metashape_row.addWidget(metashape_path, 1)
        metashape_row.addWidget(browse)
        soft_form.addRow("Chemin de metashape.exe :", metashape_row)
        self._widgets[("metashape", "executable_path")] = metashape_path

        self._metashape_hint = QLabel("")
        self._metashape_hint.setStyleSheet("color: #f59e0b;")
        self._metashape_hint.setWordWrap(True)
        self._metashape_hint.hide()
        soft_form.addRow("", self._metashape_hint)
        metashape_path.textChanged.connect(self._update_metashape_hint)
        self._update_metashape_hint(metashape_path.text())

        exiftool_timeout = QDoubleSpinBox()
        exiftool_timeout.setRange(_EXIFTOOL_TIMEOUT_MIN, _EXIFTOOL_TIMEOUT_MAX)
        exiftool_timeout.setDecimals(1)
        exiftool_timeout.setSingleStep(_EXIFTOOL_TIMEOUT_STEP)
        raw_timeout = self._config["exiftool"].get(
            "timeout_seconds", defaults["exiftool"]["timeout_seconds"]
        )
        shown_timeout, _ = _coerce_float_clamped(
            raw_timeout,
            float(defaults["exiftool"]["timeout_seconds"]),
            _EXIFTOOL_TIMEOUT_MIN,
            _EXIFTOOL_TIMEOUT_MAX,
        )
        exiftool_timeout.setValue(shown_timeout)
        soft_form.addRow("Timeout de lecture ExifTool (s) :", exiftool_timeout)
        self._widgets[("exiftool", "timeout_seconds")] = exiftool_timeout
        return soft_tab

    @staticmethod
    def _build_about_tab() -> QWidget:
        """Onglet informatif en lecture seule (aucune clé de configuration)."""
        about_tab = QWidget()
        about_tab.setObjectName("aboutTab")
        layout = QVBoxLayout(about_tab)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        app_name = html.escape(_APP_NAME)
        version = html.escape(APP_VERSION)
        author = html.escape(_APP_AUTHOR)
        license_name = html.escape(_APP_LICENSE)
        license_url = html.escape(_APP_LICENSE_URL, quote=True)
        github_url = html.escape(_APP_GITHUB_URL, quote=True)
        github_label = html.escape(
            _APP_GITHUB_URL.removeprefix("https://").removeprefix("http://")
        )

        body = QLabel(
            f"<h3 style='margin: 0 0 4px 0;'>{app_name}</h3>"
            f"<p style='margin: 0 0 12px 0; color: {MUTED};'>"
            f"Version {version}</p>"
            "<p style='margin: 0 0 12px 0;'>"
            "Outil d'analyse qualité, de tri et de préparation de jeux de "
            "photographies avant reconstruction photogrammétrique.</p>"
            f"<p style='margin: 0 0 12px 0;'>"
            f"<b>Créé par :</b> {author}</p>"
            "<table width='100%' cellspacing='0' cellpadding='0' "
            "style='margin: 24px 0 0 0;'>"
            f"<tr><td style='border-top: 1px solid {_ABOUT_SEPARATOR_COLOR}; "
            "height: 1px;'></td></tr></table>"
            f"<p style='margin: 0 0 12px 0;'>"
            f"© {_APP_COPYRIGHT_YEAR} {author},&nbsp; Licence "
            f"<a href='{license_url}' style='color: {ACCENT_SOFT};'>"
            f"{license_name}</a></p>"
            f"<p style='margin: 0 0 12px 0;'>"
            f"<b>Code source &amp; signaler un bug :</b> "
            f"<a href='{github_url}' style='color: {ACCENT_SOFT};'>"
            f"{github_label}</a><br>"
            f"<span style='color: {MUTED};'>"
            "Projet open source → retours et contributions bienvenus.</span></p>"
            f"<p style='margin: 0; color: {MUTED};'>"
            "<b>Logiciels tiers :</b> PySide6 (Qt), Pillow, ExifTool (Phil Harvey)."
            "</p>"
        )
        body.setObjectName("aboutLabel")
        body.setTextFormat(Qt.RichText)
        body.setWordWrap(True)
        body.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        body.setTextInteractionFlags(
            Qt.TextSelectableByMouse | Qt.LinksAccessibleByMouse
        )
        body.setOpenExternalLinks(True)
        layout.addWidget(body)
        layout.addStretch(1)
        return about_tab

    def _connect_dirty_tracking(self) -> None:
        """Marque un champ modifié uniquement après l'initialisation des widgets."""
        for field, widget in self._widgets.items():
            if isinstance(widget, QComboBox):
                widget.currentIndexChanged.connect(
                    lambda _index, field=field: self._dirty.add(field)
                )
            elif isinstance(widget, QCheckBox):
                widget.stateChanged.connect(
                    lambda _state, field=field: self._dirty.add(field)
                )
            elif isinstance(widget, (QSpinBox, QDoubleSpinBox)):
                widget.valueChanged.connect(
                    lambda _value, field=field: self._dirty.add(field)
                )
            elif isinstance(widget, QLineEdit):
                widget.textChanged.connect(
                    lambda _text, field=field: self._dirty.add(field)
                )
            else:
                raise TypeError(f"Type de widget non pris en charge : {type(widget).__name__}")

    @staticmethod
    def _clean_executable_text(raw: str) -> str | None:
        cleaned = raw.strip().strip('"').strip()
        return cleaned or None

    def _update_metashape_hint(self, text: str) -> None:
        cleaned = self._clean_executable_text(text)
        if cleaned is not None and not Path(cleaned).is_file():
            self._metashape_hint.setText(
                "Attention : ce chemin ne pointe pas vers un fichier existant sur ce poste."
            )
            self._metashape_hint.show()
        else:
            self._metashape_hint.clear()
            self._metashape_hint.hide()

    def _browse_executable(self, line_edit: QLineEdit) -> None:
        current = self._clean_executable_text(line_edit.text())
        start_dir = ""
        if current:
            parent = Path(current).parent
            if parent.is_dir():
                start_dir = str(parent)
        file_filter = (
            "Exécutable Metashape (metashape.exe *.exe);;Tous les fichiers (*)"
            if sys.platform == "win32"
            else "Tous les fichiers (*)"
        )
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Choisir metashape.exe",
            start_dir,
            file_filter,
        )
        if path:
            line_edit.setText(path)

    def _on_accept(self) -> None:
        self._error_label.clear()
        self._error_label.hide()
        candidate = self.config()
        try:
            validate_config(candidate)
        except ConfigError as exc:
            self._error_label.setText(str(exc))
            self._error_label.show()
            return
        self.accept()

    def config(self) -> dict[str, Any]:
        """Retourne une nouvelle copie mise à jour de la configuration.

        Seuls les champs réellement modifiés depuis l'ouverture du dialogue
        remplacent leur valeur initiale ; les autres, y compris les valeurs
        valides hors bornes des widgets ou spéciales (``max_image_pixels``),
        restent strictement inchangés. Interprète les saisies clavier en cours
        des spinboxes avant de lire les champs modifiés et applique ``strip()``
        aux champs texte (``None`` s'ils sont vides après nettoyage).
        """
        for widget in self._widgets.values():
            if isinstance(widget, QAbstractSpinBox):
                widget.interpretText()
        updated = copy.deepcopy(self._config)
        for (section, key), widget in self._widgets.items():
            if (section, key) not in self._dirty:
                continue
            if isinstance(widget, QComboBox):
                value = widget.currentData()
            elif isinstance(widget, QCheckBox):
                value = widget.isChecked()
            elif isinstance(widget, (QSpinBox, QDoubleSpinBox)):
                value = widget.value()
            elif isinstance(widget, QLineEdit):
                value = self._clean_executable_text(widget.text())
            else:
                raise TypeError(f"Type de widget non pris en charge : {type(widget).__name__}")
            updated.setdefault(section, {})[key] = value
        return updated