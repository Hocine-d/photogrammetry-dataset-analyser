"""Tests de la boîte de dialogue des paramètres (gui.settings_dialog)."""

from __future__ import annotations

import copy

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDoubleSpinBox,
    QFileDialog,
    QLabel,
    QLineEdit,
    QSpinBox,
    QTabWidget,
)

from config import validate_config
from config.defaults import default_config
from core import APP_VERSION
from gui.settings_dialog import _ANALYSIS_FIELDS, SettingsDialog


class TestSettingsDialog:
    def test_tabs_and_defaults(self, qtbot) -> None:
        config = default_config()
        dialog = SettingsDialog(config)
        qtbot.addWidget(dialog)

        tabs = dialog.findChild(QTabWidget)
        assert tabs is not None
        assert tabs.count() == 4
        assert [tabs.tabText(index) for index in range(4)] == [
            "Analyse",
            "Préparation && rapports",
            "Logiciels externes",
            "À propos",
        ]
        assert dialog._widgets[("analysis", "high_iso_warning_from")].value() == 1600
        assert dialog._widgets[("analysis", "aperture_warning_from")].value() == 16.0
        assert dialog._widgets[("analysis", "read_check_mode")].currentData() == "full"
        assert dialog._duplicates.isChecked() is True
        assert dialog._widgets[("preparation", "integrity_mode")].currentData() == "partial"
        assert dialog._widgets[("report", "html_table_max_rows")].value() == 1000
        assert dialog._widgets[("metashape", "executable_path")].text() == ""
        assert dialog._widgets[("exiftool", "timeout_seconds")].value() == 120.0

    def test_config_round_trip(self, qtbot) -> None:
        config = default_config()
        snapshot = default_config()
        dialog = SettingsDialog(config)
        qtbot.addWidget(dialog)

        dialog._widgets[("analysis", "high_iso_warning_from")].setValue(3200)
        dialog._widgets[("analysis", "aperture_warning_from")].setValue(11.5)
        dialog._widgets[("analysis", "read_check_mode")].setCurrentIndex(1)
        dialog._duplicates.setChecked(False)
        dialog._widgets[("preparation", "integrity_mode")].setCurrentIndex(1)
        dialog._widgets[("report", "html_table_max_rows")].setValue(250)
        dialog._widgets[("metashape", "executable_path")].setText(
            "C:/Agisoft/Metashape/metashape.exe"
        )
        dialog._widgets[("exiftool", "timeout_seconds")].setValue(45.0)

        result = dialog.config()

        assert result["analysis"]["high_iso_warning_from"] == 3200
        assert result["analysis"]["aperture_warning_from"] == 11.5
        assert result["analysis"]["read_check_mode"] == "header"
        assert result["analysis"]["detect_exact_duplicates"] is False
        assert result["preparation"]["integrity_mode"] == "full"
        assert result["report"]["html_table_max_rows"] == 250
        assert result["metashape"]["executable_path"] == "C:/Agisoft/Metashape/metashape.exe"
        assert result["exiftool"]["timeout_seconds"] == 45.0
        # La configuration d'entrée n'est pas mutée : config() retourne une copie.
        assert config == snapshot

    @pytest.mark.parametrize("special_pixels", [None, 2_000_000_000])
    def test_unchanged_config_is_returned_strictly_identical(
        self, qtbot, special_pixels: int | None
    ) -> None:
        config = default_config()
        config["exiftool"]["timeout_seconds"] = 1.0
        config["report"]["html_table_max_rows"] = 10
        config["analysis"]["max_image_pixels"] = special_pixels
        snapshot = copy.deepcopy(config)
        dialog = SettingsDialog(config)
        qtbot.addWidget(dialog)

        assert dialog.config() == snapshot

    @pytest.mark.parametrize("special_pixels", [None, 2_000_000_000])
    def test_single_change_only_updates_modified_field(
        self, qtbot, special_pixels: int | None
    ) -> None:
        config = default_config()
        config["exiftool"]["timeout_seconds"] = 1.0
        config["report"]["html_table_max_rows"] = 10
        config["analysis"]["max_image_pixels"] = special_pixels
        expected = copy.deepcopy(config)
        expected["analysis"]["high_iso_warning_from"] = 3200
        dialog = SettingsDialog(config)
        qtbot.addWidget(dialog)

        dialog._widgets[("analysis", "high_iso_warning_from")].setValue(3200)

        assert dialog.config() == expected

    def test_keyboard_entry_is_taken_into_account(self, qtbot) -> None:
        config = default_config()
        config["exiftool"]["timeout_seconds"] = 1.0
        expected = copy.deepcopy(config)
        expected["analysis"]["high_iso_warning_from"] = 3200
        dialog = SettingsDialog(config)
        qtbot.addWidget(dialog)

        spin = dialog._widgets[("analysis", "high_iso_warning_from")]
        spin.setKeyboardTracking(False)
        spin.lineEdit().setText("3200")

        assert dialog.config() == expected

    def test_combo_checkbox_and_line_edit_changes_are_tracked(self, qtbot) -> None:
        config = default_config()
        expected = copy.deepcopy(config)
        expected["analysis"]["read_check_mode"] = "header"
        expected["analysis"]["detect_exact_duplicates"] = False
        expected["preparation"]["integrity_mode"] = "full"
        expected["metashape"]["executable_path"] = "C:/Agisoft/Metashape/metashape.exe"
        dialog = SettingsDialog(config)
        qtbot.addWidget(dialog)

        dialog._widgets[("analysis", "read_check_mode")].setCurrentIndex(1)
        dialog._duplicates.setChecked(False)
        dialog._widgets[("preparation", "integrity_mode")].setCurrentIndex(1)
        dialog._widgets[("metashape", "executable_path")].setText(
            " C:/Agisoft/Metashape/metashape.exe "
        )

        assert dialog.config() == expected

    @pytest.mark.parametrize("special_pixels", [None, 2_000_000_000])
    def test_max_image_pixels_special_preserved_until_edited(
        self, qtbot, special_pixels: int | None
    ) -> None:
        config = default_config()
        config["analysis"]["max_image_pixels"] = special_pixels
        dialog = SettingsDialog(config)
        qtbot.addWidget(dialog)
        spin = dialog._widgets[("analysis", "max_image_pixels")]

        assert dialog.config()["analysis"]["max_image_pixels"] == special_pixels
        spin.setValue(500_000_000)
        assert dialog.config()["analysis"]["max_image_pixels"] == 500_000_000

    def test_out_of_widget_bounds_values_survive_config(self, qtbot) -> None:
        config = default_config()
        config["exiftool"]["timeout_seconds"] = 1.0
        config["report"]["html_table_max_rows"] = 10
        dialog = SettingsDialog(config)
        qtbot.addWidget(dialog)

        assert dialog._widgets[("exiftool", "timeout_seconds")].value() == 5.0
        assert dialog._widgets[("report", "html_table_max_rows")].value() == 50
        result = dialog.config()

        assert result["exiftool"]["timeout_seconds"] == 1.0
        assert result["report"]["html_table_max_rows"] == 10
        validate_config(result)

    def test_empty_executable_path_becomes_none(self, qtbot) -> None:
        config = default_config()
        config["metashape"]["executable_path"] = "C:/ancien/metashape.exe"
        dialog = SettingsDialog(config)
        qtbot.addWidget(dialog)

        dialog._widgets[("metashape", "executable_path")].clear()

        assert dialog.config()["metashape"]["executable_path"] is None

    def test_technical_test_keys_are_preserved(self, qtbot) -> None:
        config = default_config()
        config["preparation"]["reject_if_rejected_exists"] = False
        config["preparation"]["reject_if_prep_dir_exists"] = False
        dialog = SettingsDialog(config)
        qtbot.addWidget(dialog)

        result = dialog.config()

        assert result["preparation"]["reject_if_rejected_exists"] is False
        assert result["preparation"]["reject_if_prep_dir_exists"] is False

    def test_analysis_widget_types_match_field_spec(self, qtbot) -> None:
        dialog = SettingsDialog(default_config())
        qtbot.addWidget(dialog)
        for _section, key, _label, kind, _minimum, _maximum, _decimals in _ANALYSIS_FIELDS:
            widget = dialog._widgets[("analysis", key)]
            if kind == "int":
                assert isinstance(widget, QSpinBox), key
            elif kind.startswith("choice:"):
                assert widget.count() == len(kind.split(":", 1)[1].split(",")), key
            else:
                assert isinstance(widget, QDoubleSpinBox), key

    def test_browse_executable_sets_path(self, qtbot, monkeypatch) -> None:
        dialog = SettingsDialog(default_config())
        qtbot.addWidget(dialog)
        line_edit = dialog._widgets[("metashape", "executable_path")]
        monkeypatch.setattr(
            QFileDialog,
            "getOpenFileName",
            staticmethod(lambda *args, **kwargs: ("C:/Agisoft/metashape.exe", "exe")),
        )

        dialog._browse_executable(line_edit)

        assert isinstance(line_edit, QLineEdit)
        assert line_edit.text() == "C:/Agisoft/metashape.exe"

    def test_browse_executable_cancel_keeps_path(self, qtbot, monkeypatch) -> None:
        dialog = SettingsDialog(default_config())
        qtbot.addWidget(dialog)
        line_edit = dialog._widgets[("metashape", "executable_path")]
        line_edit.setText("C:/existant/metashape.exe")
        monkeypatch.setattr(
            QFileDialog,
            "getOpenFileName",
            staticmethod(lambda *args, **kwargs: ("", "")),
        )

        dialog._browse_executable(line_edit)

        assert line_edit.text() == "C:/existant/metashape.exe"

    def test_about_tab_content_and_no_config_impact(self, qtbot) -> None:
        config = default_config()
        snapshot = copy.deepcopy(config)
        dialog = SettingsDialog(config)
        qtbot.addWidget(dialog)

        tabs = dialog.findChild(QTabWidget)
        assert tabs is not None
        about_tab = tabs.widget(3)
        assert about_tab is not None
        assert about_tab.objectName() == "aboutTab"

        label = about_tab.findChild(QLabel, "aboutLabel")
        assert label is not None
        assert label.textFormat() == Qt.RichText
        assert label.openExternalLinks() is True
        assert label.textInteractionFlags() == (
            Qt.TextSelectableByMouse | Qt.LinksAccessibleByMouse
        )

        text = label.text()
        assert "Photogrammetry Dataset Analyser" in text
        assert f"Version {APP_VERSION}" in text
        assert "Créé par :" in text
        assert "Créateur :" not in text
        assert "Hocine Dahmani" in text
        assert "Hocine Dahmani,&nbsp; Licence " in text
        assert "Apache 2.0" in text
        assert "border-top: 1px solid #4b5563" in text
        assert "https://www.apache.org/licenses/LICENSE-2.0" in text
        assert "https://github.com/Hocine-d/photogrammetry-dataset-analyser" in text
        assert "PySide6" in text
        assert "Pillow" in text
        assert "ExifTool" in text
        assert dialog.config() == snapshot
