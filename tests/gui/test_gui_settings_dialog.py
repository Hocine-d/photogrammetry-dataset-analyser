"""Tests de la boîte de dialogue des paramètres (gui.settings_dialog)."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QLabel,
    QLineEdit,
    QScrollArea,
    QSpinBox,
    QTabWidget,
)

from config import load_config, save_config, validate_config
from config.defaults import default_config
from core import APP_VERSION
from core.immutable import to_plain
from gui import main_window as main_window_mod
from gui.settings_dialog import _ANALYSIS_FIELDS, SettingsDialog
from tests.conftest import FakeExifToolClient


def _set_non_default_values(dialog: SettingsDialog) -> None:
    """Donne une valeur différente du défaut aux 20 widgets exposés."""
    defaults = default_config()
    for field, widget in dialog._widgets.items():
        section, key = field
        default_value = defaults[section][key]
        if isinstance(widget, QComboBox):
            for index in range(widget.count()):
                if widget.itemData(index) != default_value:
                    widget.setCurrentIndex(index)
                    break
            else:
                raise AssertionError(f"Aucune autre option pour {field}")
        elif isinstance(widget, QCheckBox):
            widget.setChecked(not default_value)
        elif isinstance(widget, QSpinBox):
            widget.setValue(int(widget.maximum()))
        elif isinstance(widget, QDoubleSpinBox):
            widget.setValue(float(widget.maximum()))
        elif isinstance(widget, QLineEdit):
            widget.setText("C:/custom/metashape.exe")
        else:
            raise AssertionError(f"Widget inattendu : {type(widget).__name__}")


#: Valeurs non exposées volontairement différentes des défauts (valides).
_NON_EXPOSED_OVERRIDES: dict[tuple[str, str], Any] = {
    ("analysis", "max_workers"): 3,
    ("exiftool", "batch_size"): 50,
    ("exiftool", "write_timeout_seconds"): 33,
    ("preparation", "move_rejected_to"): "_CustomRej",
    ("preparation", "reject_if_rejected_exists"): False,
    ("preparation", "reject_if_prep_dir_exists"): False,
    ("preparation", "prep_dir"): "_custom_prep",
    ("preparation", "reject_if_pending_review"): False,
    ("preparation", "minimumdigits"): 4,
    ("preparation", "compute_full_sha256"): True,
    ("preparation", "archive_max_retries"): 2,
    ("report", "default_output_dir"): "_custom_reports",
    ("metashape", "headless_timeout_seconds"): 321,
    ("logging", "level"): "DEBUG",
    ("logging", "keep_files"): 2,
    ("scan", "follow_symlinks"): True,
    ("scan", "pixel_extensions"): [".jpg", ".png"],
}


def _non_default_config() -> dict[str, Any]:
    """Config valide où tous les champs exposés et les clés non exposées listées diffèrent du défaut."""
    config = default_config()
    config["analysis"].update(
        {
            "aperture_warning_from": 11.5,
            "high_iso_warning_from": 3200,
            "burst_interval_seconds": 2.5,
            "burst_min_length": 4,
            "max_image_pixels": 50_000_000,
            "max_decode_memory_mb": 1024,
            "detect_exact_duplicates": False,
            "focal_group_rounding_mm": 0.5,
            "slow_shutter_min_s": 0.05,
            "slow_shutter_factor": 2.5,
            "slow_shutter_min_sample": 20,
            "regularity_run_min_length": 8,
            "regularity_tolerance_ratio": 0.5,
            "regularity_break_factor": 3.0,
            "regularity_significant_coverage": 0.5,
            "read_check_mode": "header",
        }
    )
    config["preparation"]["integrity_mode"] = "full"
    config["report"]["html_table_max_rows"] = 250
    config["metashape"]["executable_path"] = "C:/custom/metashape.exe"
    config["exiftool"]["timeout_seconds"] = 45.0
    for (section, key), value in _NON_EXPOSED_OVERRIDES.items():
        config[section][key] = value
    config["analysis"]["custom_unknown_key"] = "keep-me"
    config["custom_top_section"] = {"nested": [1, 2]}
    validate_config(config)
    return config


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
        assert dialog._widgets[("analysis", "read_check_mode")].currentData() == "auto"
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
        read_check_combo = dialog._widgets[("analysis", "read_check_mode")]
        read_check_combo.setCurrentIndex(read_check_combo.findData("header"))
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

        read_check_combo = dialog._widgets[("analysis", "read_check_mode")]
        read_check_combo.setCurrentIndex(read_check_combo.findData("header"))
        dialog._duplicates.setChecked(False)
        dialog._widgets[("preparation", "integrity_mode")].setCurrentIndex(1)
        dialog._widgets[("metashape", "executable_path")].setText(
            " C:/Agisoft/Metashape/metashape.exe "
        )

        assert dialog.config() == expected

    def test_read_check_mode_explicit_selections_and_missing_key(self, qtbot) -> None:
        dialog = SettingsDialog(default_config())
        qtbot.addWidget(dialog)
        combo = dialog._widgets[("analysis", "read_check_mode")]
        assert [combo.itemData(index) for index in range(combo.count())] == [
            "auto",
            "full",
            "header",
        ]

        combo.setCurrentIndex(combo.findData("full"))
        assert dialog.config()["analysis"]["read_check_mode"] == "full"
        combo.setCurrentIndex(combo.findData("auto"))
        assert dialog.config()["analysis"]["read_check_mode"] == "auto"
        combo.setCurrentIndex(combo.findData("header"))
        assert dialog.config()["analysis"]["read_check_mode"] == "header"

        config_without_key = default_config()
        del config_without_key["analysis"]["read_check_mode"]
        dialog_without_key = SettingsDialog(config_without_key)
        qtbot.addWidget(dialog_without_key)
        assert (
            dialog_without_key._widgets[("analysis", "read_check_mode")].currentData()
            == "auto"
        )
        assert (
            dialog_without_key.config()["analysis"]["read_check_mode"] == "auto"
        )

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

    def test_reset_all_button_placement_label_and_initial_state(self, qtbot) -> None:
        dialog = SettingsDialog(default_config())
        qtbot.addWidget(dialog)

        button = dialog._reset_all_button
        assert len(dialog._widgets) == 20
        assert button.text() == "Tout réinitialiser"
        assert button.objectName() == "resetAllButton"

        tabs = dialog.findChild(QTabWidget)
        assert tabs is not None
        analysis_scroll = tabs.widget(0)
        assert isinstance(analysis_scroll, QScrollArea)
        analysis_content = analysis_scroll.widget()
        assert analysis_content is not None
        assert analysis_content.isAncestorOf(button) is True

        form = analysis_content.layout()
        assert isinstance(form, QFormLayout)
        last_index = form.count() - 1
        row, _role = form.getItemPosition(last_index)
        assert row == form.rowCount() - 1
        reset_layout = form.itemAt(last_index).layout()
        assert reset_layout is not None
        assert reset_layout.indexOf(button) >= 0

        dup_index = next(
            i
            for i in range(form.count())
            if form.itemAt(i).widget() is dialog._duplicates
        )
        assert form.getItemPosition(dup_index)[0] < row
        assert button.isEnabled() is False

    def test_reset_all_button_enablement_tracks_exposed_fields_only(self, qtbot) -> None:
        dialog = SettingsDialog(default_config())
        qtbot.addWidget(dialog)
        button = dialog._reset_all_button
        assert button.isEnabled() is False

        iso = dialog._widgets[("analysis", "high_iso_warning_from")]
        iso.setValue(3200)
        assert button.isEnabled() is True
        iso.setValue(1600)
        assert button.isEnabled() is False

        read_check = dialog._widgets[("analysis", "read_check_mode")]
        read_check.setCurrentIndex(read_check.findData("header"))
        assert button.isEnabled() is True
        read_check.setCurrentIndex(read_check.findData("auto"))
        assert button.isEnabled() is False

        dialog._duplicates.setChecked(False)
        assert button.isEnabled() is True
        dialog._duplicates.setChecked(True)
        assert button.isEnabled() is False

        integrity = dialog._widgets[("preparation", "integrity_mode")]
        integrity.setCurrentIndex(integrity.findData("full"))
        assert button.isEnabled() is True
        integrity.setCurrentIndex(integrity.findData("partial"))
        assert button.isEnabled() is False

        rows = dialog._widgets[("report", "html_table_max_rows")]
        rows.setValue(500)
        assert button.isEnabled() is True
        rows.setValue(1000)
        assert button.isEnabled() is False

        exe = dialog._widgets[("metashape", "executable_path")]
        exe.setText("C:/custom/metashape.exe")
        assert button.isEnabled() is True
        exe.clear()
        assert button.isEnabled() is False

        timeout = dialog._widgets[("exiftool", "timeout_seconds")]
        timeout.setValue(60.0)
        assert button.isEnabled() is True
        timeout.setValue(120.0)
        assert button.isEnabled() is False

        # Des clés non exposées non standard ne réactivent pas le bouton.
        non_exposed_cfg = default_config()
        non_exposed_cfg["scan"]["follow_symlinks"] = True
        non_exposed_cfg["preparation"]["minimumdigits"] = 4
        non_exposed_cfg["analysis"]["max_workers"] = 2
        other_dialog = SettingsDialog(non_exposed_cfg)
        qtbot.addWidget(other_dialog)
        assert other_dialog._reset_all_button.isEnabled() is False

    def test_reset_all_restores_20_defaults_and_preserves_non_exposed(self, qtbot) -> None:
        config = _non_default_config()
        snapshot = copy.deepcopy(config)
        defaults = default_config()
        dialog = SettingsDialog(config)
        qtbot.addWidget(dialog)

        exposed_fields = tuple(dialog._widgets)
        assert len(exposed_fields) == 20
        for section, key in exposed_fields:
            assert config[section][key] != defaults[section][key], (section, key)

        # Modifie aussi les widgets pour que l'état courant diffère à la fois de
        # l'ouverture et des défauts.
        _set_non_default_values(dialog)
        current = dialog.config()
        for section, key in exposed_fields:
            assert current[section][key] != defaults[section][key], (section, key)
        assert dialog._reset_all_button.isEnabled() is True
        assert dialog._metashape_hint.isHidden() is False

        dialog._reset_all_button.click()

        expected = copy.deepcopy(config)
        for section, key in exposed_fields:
            expected[section][key] = defaults[section][key]
        result = dialog.config()

        assert result == expected
        validate_config(result)
        assert config == snapshot
        assert set(exposed_fields) <= dialog._dirty
        assert dialog._reset_all_button.isEnabled() is False
        assert dialog._widgets[("metashape", "executable_path")].text() == ""
        assert dialog._metashape_hint.text() == ""
        assert dialog._metashape_hint.isHidden() is True
        assert result["preparation"]["reject_if_rejected_exists"] is False
        assert result["preparation"]["reject_if_prep_dir_exists"] is False
        assert result["scan"]["pixel_extensions"] == [".jpg", ".png"]
        assert result["analysis"]["custom_unknown_key"] == "keep-me"
        assert result["custom_top_section"] == {"nested": [1, 2]}

        # Le bouton redevient actif si l'utilisateur modifie à nouveau un champ.
        timeout = dialog._widgets[("exiftool", "timeout_seconds")]
        timeout.setValue(80.0)
        assert dialog._reset_all_button.isEnabled() is True
        after_second_edit = dialog.config()
        for section, key in exposed_fields:
            expected_value = (
                80.0
                if (section, key) == ("exiftool", "timeout_seconds")
                else defaults[section][key]
            )
            assert after_second_edit[section][key] == expected_value

    @pytest.mark.parametrize(
        ("section", "key", "special"),
        [
            ("analysis", "max_image_pixels", None),
            ("analysis", "max_image_pixels", 2_000_000_000),
            ("exiftool", "timeout_seconds", 1.0),
            ("report", "html_table_max_rows", 10),
        ],
    )
    def test_reset_all_overrides_special_and_out_of_bounds_values(
        self, qtbot, section: str, key: str, special: Any
    ) -> None:
        config = default_config()
        config[section][key] = special
        defaults = default_config()
        dialog = SettingsDialog(config)
        qtbot.addWidget(dialog)

        assert dialog.config()[section][key] == special
        # Même si un spinbox affiche déjà la valeur bornée/défaut, la valeur
        # effective de config() n'est pas au défaut : le bouton doit être actif.
        assert dialog._reset_all_button.isEnabled() is True

        dialog._reset_all_button.click()

        result = dialog.config()
        assert result[section][key] == defaults[section][key]
        assert result == defaults
        assert dialog._reset_all_button.isEnabled() is False

    def test_reset_all_clears_pending_keyboard_entry_and_error_label(self, qtbot) -> None:
        config = default_config()
        dialog = SettingsDialog(config)
        qtbot.addWidget(dialog)

        # Un autre champ modifié rend le bouton actif ; le spin suivant a du texte
        # non encore validé (keyboardTracking=False).
        dialog._widgets[("analysis", "aperture_warning_from")].setValue(11.0)
        spin = dialog._widgets[("analysis", "high_iso_warning_from")]
        spin.setKeyboardTracking(False)
        spin.lineEdit().setText("7777")
        assert spin.value() == 1600
        assert dialog._reset_all_button.isEnabled() is True
        dialog._error_label.setText("Erreur précédente")
        dialog._error_label.show()

        dialog._reset_all_button.click()

        assert dialog.config()["analysis"]["high_iso_warning_from"] == 1600
        assert spin.lineEdit().text() == "1600"
        assert dialog._error_label.isHidden() is True
        assert dialog._reset_all_button.isEnabled() is False

    def test_reset_all_click_writes_nothing_to_disk(
        self, qtbot, isolated_settings_path: Path, monkeypatch
    ) -> None:
        import config.loader as cfg_loader

        initial = _non_default_config()
        save_config(initial, isolated_settings_path)
        disk_before = isolated_settings_path.read_bytes()

        def _forbidden_save(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError(
                "save_config ne doit pas être appelé par la réinitialisation."
            )

        monkeypatch.setattr(cfg_loader, "save_config", _forbidden_save)
        monkeypatch.setattr("config.save_config", _forbidden_save)

        dialog = SettingsDialog(load_config(isolated_settings_path))
        qtbot.addWidget(dialog)
        dialog._reset_all_button.click()
        dialog.reject()

        assert isolated_settings_path.read_bytes() == disk_before
        assert dialog.result() == QDialog.DialogCode.Rejected

    def test_main_window_reset_then_cancel_abandons_everything(
        self, make_main_window, isolated_settings_path: Path, modal_dialogs, monkeypatch
    ) -> None:
        del modal_dialogs  # garantit l'absence de modale bloquante
        initial = _non_default_config()
        save_config(initial, isolated_settings_path)
        disk_before = isolated_settings_path.read_bytes()
        win = make_main_window(
            config=initial, exiftool_client=FakeExifToolClient(available=False)
        )

        save_calls: list[Any] = []
        monkeypatch.setattr(
            main_window_mod, "save_config", lambda *a, **kw: save_calls.append((a, kw))
        )

        captured: list[SettingsDialog] = []

        class _CancelDialog(SettingsDialog):
            def __init__(self, cfg: Mapping[str, Any], parent: Any = None) -> None:
                super().__init__(cfg, parent)
                captured.append(self)

            def exec(self) -> int:
                self._reset_all_button.click()
                assert isolated_settings_path.read_bytes() == disk_before
                self.reject()
                return self.result()

        monkeypatch.setattr(main_window_mod, "SettingsDialog", _CancelDialog)

        win._open_settings()

        assert len(captured) == 1
        assert save_calls == []
        assert isolated_settings_path.read_bytes() == disk_before
        assert win.session.config == initial

    def test_main_window_reset_then_ok_saves_defaults_and_non_exposed(
        self, make_main_window, isolated_settings_path: Path, modal_dialogs, monkeypatch
    ) -> None:
        del modal_dialogs
        initial = _non_default_config()
        save_config(initial, isolated_settings_path)
        disk_before = isolated_settings_path.read_bytes()
        win = make_main_window(
            config=initial, exiftool_client=FakeExifToolClient(available=False)
        )

        real_save = main_window_mod.save_config
        save_calls: list[Any] = []

        def _recording_save(cfg: Mapping[str, Any]) -> None:
            save_calls.append(cfg)
            real_save(cfg)

        monkeypatch.setattr(main_window_mod, "save_config", _recording_save)
        defaults = default_config()
        captured_exposed: list[tuple[str, str]] = []

        class _OkDialog(SettingsDialog):
            def exec(self) -> int:
                nonlocal captured_exposed
                captured_exposed = list(self._widgets)
                self._reset_all_button.click()
                # Le clic seul n'a rien enregistré sur le disque.
                assert isolated_settings_path.read_bytes() == disk_before
                self._on_accept()  # bouton OK (validate_config + accept)
                return self.result()

        monkeypatch.setattr(main_window_mod, "SettingsDialog", _OkDialog)

        win._open_settings()

        assert len(captured_exposed) == 20
        assert len(save_calls) == 1
        assert isolated_settings_path.is_file()
        persisted = to_plain(load_config(isolated_settings_path))
        session_cfg = win.session.config
        for section, key in captured_exposed:
            assert persisted[section][key] == defaults[section][key], (section, key)
            assert session_cfg[section][key] == defaults[section][key], (section, key)

        for (section, key), value in _NON_EXPOSED_OVERRIDES.items():
            assert persisted[section][key] == value, (section, key)
            assert session_cfg[section][key] == value, (section, key)
        assert persisted["analysis"]["custom_unknown_key"] == "keep-me"
        assert persisted["custom_top_section"] == {"nested": [1, 2]}
        assert persisted["analysis"]["high_iso_warning_from"] == 1600
