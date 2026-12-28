"""Tests de style Qt (QSS / SVG) des contrôles de l'interface.

Vérifie les contrôles à coche neutre (icône ``resources/check.svg``, coche verte
sans rouge d'erreur) et les hauteurs fixes de mise en page.
"""

from __future__ import annotations

from pathlib import Path

from tests.conftest import FakeExifToolClient


def test_report_inventory_checkbox_has_neutral_green_checkmark(
    make_main_window,
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    checkbox = win.report_panel.inventory_checkbox
    style = checkbox.styleSheet()
    icon = Path(__file__).resolve().parents[2] / "resources" / "check.svg"

    assert checkbox.isChecked() is False
    assert checkbox.objectName() == "reportInventoryCheckbox"
    assert "QCheckBox#reportInventoryCheckbox::indicator:checked" in style
    assert f'image: url("{icon.as_posix()}")' in style
    assert "#ef4444" not in style
    assert icon.is_file()
    assert "#22c55e" in icon.read_text(encoding="utf-8")


def test_preparation_keep_names_checkbox_has_neutral_green_checkmark(
    make_main_window,
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    checkbox = win.preparation_panel.keep_names_checkbox
    style = checkbox.styleSheet()
    icon = Path(__file__).resolve().parents[2] / "resources" / "check.svg"
    inventory_style = win.report_panel.inventory_checkbox.styleSheet()

    assert checkbox.isChecked() is False
    assert checkbox.objectName() == "keepNamesCheckbox"
    assert "QCheckBox#keepNamesCheckbox::indicator:checked" in style
    assert f'image: url("{icon.as_posix()}")' in style
    assert "#ef4444" not in style
    assert style.replace("keepNamesCheckbox", "reportInventoryCheckbox") == (
        inventory_style
    )


def test_metashape_activity_row_has_fixed_32px_height(make_main_window) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    row = win.metashape_panel.metashape_activity_row
    assert row.minimumHeight() == 32
    assert row.maximumHeight() == 32
