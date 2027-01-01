"""Tests de style Qt (QSS / SVG) des contrôles de l'interface.

Vérifie les contrôles à coche neutre (icône ``resources/check.svg``, coche verte
sans rouge d'erreur) et les hauteurs fixes de mise en page.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QGridLayout

from tests.conftest import FakeExifToolClient
from tests.factories import make_photo, make_report
from tests.gui.main_window_helpers import _install_complete_report


def test_report_inventory_checkbox_has_neutral_green_checkmark(
    make_main_window,
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    checkbox = win.report_panel.inventory_checkbox
    style = checkbox.styleSheet()
    icon = Path(__file__).resolve().parents[2] / "resources" / "check.svg"

    assert checkbox.isChecked() is False
    assert checkbox.text() == "Inclure l'inventaire tabulaire détaillé (.csv)"
    assert checkbox.toolTip() == (
        "Ajoute un inventaire CSV d'une ligne par photographie "
        "(tableau à 28 colonnes), sans coordonnées GPS."
    )
    assert checkbox.objectName() == "reportInventoryCheckbox"
    assert "QCheckBox#reportInventoryCheckbox::indicator:checked" in style
    assert f'image: url("{icon.as_posix()}")' in style
    assert "#ef4444" not in style
    assert icon.is_file()
    assert "#22c55e" in icon.read_text(encoding="utf-8")


def test_report_json_checkbox_has_neutral_green_checkmark_below_inventory(
    make_main_window,
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    panel = win.report_panel
    checkbox = panel.json_checkbox
    grid = panel.layout()

    assert checkbox.isChecked() is False
    assert checkbox.text() == "Inclure l'export des données structurées JSON (.json)"
    assert checkbox.toolTip() == (
        "Ajoute un export JSON structuré de tout le dataset, destiné aux "
        "traitements automatisés, sans coordonnées GPS."
    )
    assert checkbox.objectName() == "reportJsonCheckbox"
    assert checkbox.styleSheet() == panel.inventory_checkbox.styleSheet().replace(
        "reportInventoryCheckbox", "reportJsonCheckbox"
    )
    assert grid is not None
    assert grid.getItemPosition(grid.indexOf(panel.inventory_checkbox))[:2] == (1, 0)
    assert grid.getItemPosition(grid.indexOf(panel.json_checkbox))[:2] == (2, 0)


def test_report_panel_row_gaps_increased_without_height_growth(
    make_main_window, dataset_dir: Path, qt_app
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    _install_complete_report(
        win, make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    )
    win.resize(1100, 800)
    win.show()
    win.go_to_space(3)
    for _ in range(8):
        qt_app.processEvents()

    panel = win.report_panel
    assert panel.isVisible()
    edit = panel.output_dir_edit
    inventory = panel.inventory_checkbox
    json_box = panel.json_checkbox
    export = panel.export_button
    # Écarts entre lignes : 10 px sous le dossier et entre les deux cases (+2 px
    # chacun), compensés par une marge basse de grille réduite de 4 px (hauteur
    # du panneau inchangée).
    assert inventory.geometry().top() - (edit.geometry().bottom() + 1) == 10
    assert json_box.geometry().top() - (inventory.geometry().bottom() + 1) == 10
    assert export.geometry().top() - (json_box.geometry().bottom() + 1) == 2
    layout = panel.layout()
    assert isinstance(layout, QGridLayout)
    assert layout.verticalSpacing() == 2
    assert layout.rowMinimumHeight(1) == 28
    assert layout.rowMinimumHeight(2) == 28
    margins = layout.contentsMargins()
    assert margins.bottom() == margins.left() - 4
    win.close()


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
