"""Tests Qt du tableau de bord et de la barre de filtres (``gui/results_view.py``).

Couvre ``TestDashboard`` (cartes, compteurs, grille, infobulles et filtres de
groupe) et ``TestFilterBar`` (libellés au repos, largeurs, peuplement et reset).
"""

from __future__ import annotations

from typing import cast

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QFontMetrics, QStandardItemModel
from PySide6.QtWidgets import QGridLayout, QLabel

from core.models import GpsData, GpsState, Severity
from gui.results_view import DashboardWidget, FilterBar
from gui.ui_helpers import IdleTextComboBox
from rules.catalog import rule_label
from tests.factories import make_finding, make_photo, make_report, make_summary
from tests.gui.results_view_helpers import broken, photo_a, photo_b

# ``from gui import APP_STYLESHEET`` reste un import local dans le test de grille.


class TestDashboard:
    def test_update_report_fills_cards(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        report = make_report(
            photos=(photo_a(), broken()),
            findings=(
                make_finding("iso_high", Severity.ATTENTION, ("a.jpg",)),
                make_finding("unreadable_file", Severity.PROBLEMATIQUE, ("broken.jpg",)),
                make_finding("camera_summary", Severity.INFORMATION, ()),
            ),
            summary=make_summary(
                total_files_detected=5,
                images_supported=2,
                non_image_files_ignored=2,
                unreadable_files=1,
                total_volume_bytes=3 * 1024 * 1024,
            ),
        )

        dashboard.update_report(report)

        labels = dashboard.labels
        assert labels["total_files"].text() == (
            "5 <span style='color:#9aa3b2;'>"
            "(dont 2 non images ignorés)</span>"
        )
        assert labels["images_supported"].text() == (
            "2 <span style='color:#ef4444;'>(dont 1 illisible)</span>"
        )
        assert labels["date_range"].text() == (
            "01/01/2026 10:00 "
            "<span style='color:#f59e0b;'>(+ 1 sans date)</span>"
        )
        assert labels["gps"].text() == "1 / 2 (50\u00a0%)"
        assert "unreadable" not in labels
        assert labels["volume"].text() == "3,0\u00a0Mo"
        assert labels["formats"].text() == (
            '<a href="JPEG" style="color:#ffffff; text-decoration:none;">'
            "JPEG (1)</a>"
        )
        assert labels["cameras"].text() == "1 appareil, 1 objectif, focale 35 mm"
        assert labels["metadata"].text() == "1 / 2 photographies (50 %)"
        assert labels["findings"].text() == (
            "<span style='color:#ef4444;'>Problématique : 1,</span> "
            "<span style='color:#6b7280;'>Avertissement : 0,</span> "
            "<span style='color:#e6ea08;'>Attention : 1</span>"
        )
        assert "Information" not in labels["findings"].text()

    def test_clear_resets_cards(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(make_report(photos=(photo_a(),)))

        dashboard.clear()

        for label in dashboard.labels.values():
            assert label.text() == "—"

    def test_empty_report(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(make_report())
        assert dashboard.labels["total_files"].text() == "0"
        assert dashboard.labels["formats"].text() == "—"
        assert dashboard.labels["gps"].text() == (
            "<span style='color:#9aa3b2;'>Aucune</span>"
        )
        assert dashboard.labels["date_range"].text() == (
            "<span style='color:#9aa3b2;'>Aucune</span>"
        )
        assert dashboard.labels["cameras"].text() == (
            "0 appareil, 0 objectif, "
            "<span style='color:#9aa3b2;'>focale non renseignée</span>"
        )
        assert dashboard.labels["metadata"].text() == "0 / 0 photographies (0 %)"

    def test_images_supported_title_is_analysed(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        captions = [label.text() for label in dashboard.findChildren(QLabel)]
        assert "Photographies analysées" in captions
        assert "Couverture GPS" in captions
        assert "Appareils | objectifs | focales" in captions
        assert "Plage temporelle" in captions
        assert "Volume des photographies analysées" in captions
        assert "Photographies prises en charge" not in captions
        assert "Fichiers illisibles" not in captions
        assert "Appareils / objectifs / focales" not in captions
        assert "Fichiers non images ignorés" not in captions
        assert "images_supported" in dashboard.labels
        assert "gps" in dashboard.labels
        assert (
            dashboard.labels["images_supported"].objectName()
            == "dashboard_images_supported"
        )
        assert dashboard.labels["gps"].objectName() == "dashboard_gps"
        assert dashboard.labels["cameras"].objectName() == "dashboard_cameras"
        assert dashboard.labels["date_range"].objectName() == "dashboard_date_range"
        assert "ignored" not in dashboard.labels

    @pytest.mark.parametrize(
        ("unreadable", "expected"),
        [
            (0, "3"),
            (1, "3 <span style='color:#ef4444;'>(dont 1 illisible)</span>"),
            (2, "3 <span style='color:#ef4444;'>(dont 2 illisibles)</span>"),
            (12, "3 <span style='color:#ef4444;'>(dont 12 illisibles)</span>"),
        ],
    )
    def test_images_supported_mentions_unreadable(
        self, qtbot, unreadable: int, expected: str
    ) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(
                summary=make_summary(
                    images_supported=3,
                    unreadable_files=unreadable,
                )
            )
        )
        text = dashboard.labels["images_supported"].text()
        assert text == expected
        if unreadable == 0:
            assert "<span" not in text
        else:
            assert "#ef4444" in text
        assert "unreadable" not in dashboard.labels
        assert "gps" in dashboard.labels

    def test_gps_coverage_without_gps_is_grey(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(photos=(make_photo("a.jpg"), make_photo("b.jpg")))
        )
        text = dashboard.labels["gps"].text()
        assert text == "<span style='color:#9aa3b2;'>Aucune</span>"
        assert "#ef4444" not in text

    def test_gps_coverage_without_incomplete_is_plain(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(
                photos=(
                    make_photo("a.jpg", gps=GpsData(48.0, 2.0), gps_state=GpsState.OK),
                    make_photo("b.jpg", gps=GpsData(49.0, 3.0), gps_state=GpsState.OK),
                    make_photo("c.jpg"),
                )
            )
        )
        text = dashboard.labels["gps"].text()
        assert text == "2 / 3 (67\u00a0%)"
        assert "<span" not in text

    def test_gps_coverage_incomplete_singular(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(
                photos=(
                    make_photo("a.jpg", gps=GpsData(48.0, 2.0), gps_state=GpsState.OK),
                    make_photo("b.jpg", gps_state=GpsState.INCOMPLETE),
                    make_photo("c.jpg"),
                    make_photo("d.jpg"),
                )
            )
        )
        assert dashboard.labels["gps"].text() == (
            "1 <span style='color:#f59e0b;'>(+ 1 invalide)</span> / 4 (25\u00a0%)"
        )

    def test_gps_coverage_incomplete_plural(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(
                photos=(
                    make_photo("a.jpg", gps=GpsData(48.0, 2.0), gps_state=GpsState.OK),
                    make_photo("b.jpg", gps_state=GpsState.INCOMPLETE),
                    make_photo("c.jpg", gps_state=GpsState.INCOMPLETE),
                    make_photo("d.jpg"),
                )
            )
        )
        assert dashboard.labels["gps"].text() == (
            "1 <span style='color:#f59e0b;'>(+ 2 invalides)</span> / 4 (25\u00a0%)"
        )

    def test_gps_coverage_incomplete_without_valid_gps(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(
                photos=(
                    make_photo("a.jpg", gps_state=GpsState.INCOMPLETE),
                    make_photo("b.jpg", gps_state=GpsState.INCOMPLETE),
                )
            )
        )
        assert dashboard.labels["gps"].text() == (
            "0 <span style='color:#f59e0b;'>(+ 2 invalides)</span> / 2 (0\u00a0%)"
        )

    def test_cameras_and_lenses_plural(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(
                photos=(
                    make_photo("a.jpg", camera_make="Canon", camera_model="R5", lens_model="RF24-105"),
                    make_photo("b.jpg", camera_make="Nikon", camera_model="Z7", lens_model="Z24-70"),
                    make_photo("c.jpg", camera_make="Sony", camera_model="A7", lens_model="FE24-70"),
                )
            )
        )
        assert dashboard.labels["cameras"].text() == (
            "3 appareils, 3 objectifs, "
            "<span style='color:#9aa3b2;'>focale non renseignée</span>"
        )

    def test_cameras_focal_not_provided(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(photos=(make_photo("a.jpg", focal_length_mm=None),))
        )
        assert dashboard.labels["cameras"].text() == (
            "0 appareil, 0 objectif, "
            "<span style='color:#9aa3b2;'>focale non renseignée</span>"
        )

    def test_cameras_focal_single_integer(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(photos=(make_photo("a.jpg", focal_length_mm=55.0),))
        )
        assert dashboard.labels["cameras"].text() == "0 appareil, 0 objectif, focale 55 mm"

    def test_cameras_focal_single_decimal(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(photos=(make_photo("a.jpg", focal_length_mm=4.5),))
        )
        assert dashboard.labels["cameras"].text() == "0 appareil, 0 objectif, focale 4,5 mm"

    def test_cameras_focal_multiple(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(
                photos=(
                    make_photo("a.jpg", focal_length_mm=35.0),
                    make_photo("b.jpg", focal_length_mm=50.0),
                    make_photo("c.jpg", focal_length_mm=85.0),
                )
            )
        )
        assert dashboard.labels["cameras"].text() == (
            "0 appareil, 0 objectif, "
            "<span style='color:#f59e0b;'>3 focales (mixtes)</span>"
        )

    def test_cameras_focal_rounding_comes_from_config(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(
                photos=(
                    make_photo("a.jpg", focal_length_mm=35.2),
                    make_photo("b.jpg", focal_length_mm=35.4),
                ),
                analysis_config={"analysis": {"focal_group_rounding_mm": 1.0}},
            )
        )
        assert dashboard.labels["cameras"].text() == "0 appareil, 0 objectif, focale 35 mm"

    def test_volume_uses_french_decimal(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(summary=make_summary(total_volume_bytes=int(480.9 * 1024 * 1024)))
        )
        assert dashboard.labels["volume"].text() == "480,9\u00a0Mo"

    def test_volume_uses_adaptive_units(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(summary=make_summary(total_volume_bytes=1024))
        )
        assert dashboard.labels["volume"].text() == "1,0\u00a0Ko"

        dashboard.update_report(
            make_report(summary=make_summary(total_volume_bytes=1024 ** 3))
        )
        assert dashboard.labels["volume"].text() == "1,00\u00a0Go"

    def test_total_files_mentions_one_ignored(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(
                summary=make_summary(
                    total_files_detected=113,
                    non_image_files_ignored=1,
                )
            )
        )
        assert dashboard.labels["total_files"].text() == (
            "113 <span style='color:#9aa3b2;'>(dont 1 non image ignoré)</span>"
        )
        assert "Plage temporelle" in [
            label.text() for label in dashboard.findChildren(QLabel)
        ]

    @pytest.mark.parametrize(
        ("ignored", "expected"),
        [
            (2, "113 <span style='color:#9aa3b2;'>(dont 2 non images ignorés)</span>"),
            (10, "113 <span style='color:#9aa3b2;'>(dont 10 non images ignorés)</span>"),
        ],
    )
    def test_total_files_mentions_ignored(
        self, qtbot, ignored: int, expected: str
    ) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(
                summary=make_summary(
                    total_files_detected=113,
                    non_image_files_ignored=ignored,
                )
            )
        )
        assert dashboard.labels["total_files"].text() == expected

    def test_grid_order_matches_requested_rows(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        expected = [
            "total_files",
            "images_supported",
            "volume",
            "date_range",
            "gps",
            "formats",
            "cameras",
            "metadata",
            "findings",
        ]
        grid = dashboard.content.layout()
        assert isinstance(grid, QGridLayout)
        for position, key in enumerate(expected):
            item = grid.itemAtPosition(position // 3, position % 3)
            assert item is not None
            card = item.widget()
            assert card is not None
            assert card is dashboard.labels[key].parentWidget()
            assert card.objectName() == "statCard"

    def test_grid_has_dark_separators_above_and_below_rows(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        grid = dashboard.content.layout()
        assert isinstance(grid, QGridLayout)
        margins = grid.contentsMargins()
        assert margins.left() == grid.spacing() == DashboardWidget._GRID_SPACING
        assert margins.left() == DashboardWidget._GRID_MARGINS
        assert margins.right() == grid.spacing()
        assert margins.top() == grid.spacing()
        assert margins.bottom() == grid.spacing()
        card = dashboard.labels["total_files"].parentWidget()
        assert card is not None
        card_layout = card.layout()
        assert card_layout is not None
        card_margins = card_layout.contentsMargins()
        assert (
            card_margins.left(),
            card_margins.top(),
            card_margins.right(),
            card_margins.bottom(),
        ) == DashboardWidget._CARD_MARGINS

    def test_stat_labels_have_transparent_background(self, qtbot) -> None:
        from gui import APP_STYLESHEET

        assert (
            "QFrame#statCard QLabel { background: transparent; border: none; }"
            in APP_STYLESHEET
        )

    def test_wrapped_values_keep_full_height_and_scroll_locally(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(photos=(photo_a(), photo_b(), broken()))
        )
        dashboard.resize(1200, 140)
        dashboard.show()
        qtbot.wait(20)

        scroll = dashboard.scroll_area.verticalScrollBar()
        assert scroll.maximum() > 0
        assert scroll.isVisible()
        for label in dashboard.labels.values():
            assert label.wordWrap() is True
            assert label.height() >= label.heightForWidth(label.width())

        dashboard.resize(1200, 400)
        qtbot.wait(20)

        assert scroll.maximum() == 0
        assert not scroll.isVisible()
        for label in dashboard.labels.values():
            assert label.height() >= label.heightForWidth(label.width())

    def test_all_cards_expose_static_tooltips(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)

        assert set(DashboardWidget._TOOLTIPS) == set(dashboard.labels)
        for key, text in DashboardWidget._TOOLTIPS.items():
            assert text
            label = dashboard.labels[key]
            assert label.toolTip() == text
            card = label.parentWidget()
            assert card is not None
            assert card.toolTip() == text
            for child in card.findChildren(QLabel):
                assert child.toolTip() == text

    def test_formats_show_photo_counts(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(
                photos=(
                    make_photo("a.jpg", format="JPEG"),
                    make_photo("b.jpg", format="JPEG"),
                    make_photo("c.png", format="PNG"),
                    make_photo("d.webp", format="WEBP"),
                    make_photo("e.webp", format="WEBP"),
                    make_photo("f.webp", format="WEBP"),
                )
            )
        )
        assert dashboard.labels["formats"].text() == (
            '<a href="WEBP" style="color:#ffffff; text-decoration:none;">'
            "WEBP (3)</a>, "
            '<a href="JPEG" style="color:#ffffff; text-decoration:none;">'
            "JPEG (2)</a>, "
            '<a href="PNG" style="color:#ffffff; text-decoration:none;">'
            "PNG (1)</a>"
        )

    def test_single_format_without_missing_is_plain_text(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(
                photos=(
                    make_photo("a.jpg", format="JPEG"),
                    make_photo("b.jpg", format="JPEG"),
                )
            )
        )
        text = dashboard.labels["formats"].text()
        assert text == "JPEG (2)"
        assert "<a " not in text

    def test_format_link_emits_group_requested(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(
                photos=(
                    make_photo("a.jpg", format="JPEG"),
                    make_photo("b.png", format="PNG"),
                )
            )
        )
        received: list[tuple[str, object, str]] = []
        dashboard.group_requested.connect(
            lambda kind, key, label: received.append((kind, key, label))
        )
        label = dashboard.labels["formats"]
        assert label.textFormat() == Qt.RichText
        assert label.openExternalLinks() is False
        assert label.textInteractionFlags() & Qt.LinksAccessibleByMouse

        label.linkActivated.emit("PNG")

        assert received == [("format", "PNG", "PNG")]

    def test_single_format_with_missing_format_stays_clickable(self, qtbot) -> None:
        dashboard = DashboardWidget()
        qtbot.addWidget(dashboard)
        dashboard.update_report(
            make_report(
                photos=(
                    make_photo("a.jpg", format="JPEG"),
                    make_photo("b.jpg", format=None),
                )
            )
        )
        assert dashboard.labels["formats"].text() == (
            '<a href="JPEG" style="color:#ffffff; text-decoration:none;">'
            "JPEG (1)</a>"
        )


class TestFilterBar:
    def test_closed_field_shows_filter_name_but_popup_items_are_kept(self, qtbot) -> None:
        bar = FilterBar()
        qtbot.addWidget(bar)
        expected = (
            (bar.rule, "Règle", "Règle : tous"),
            (bar.severity, "Niveau", "Niveau : tous"),
            (bar.camera, "Appareil", "Appareil : tous"),
            (bar.focal, "Focale", "Focale : tous"),
            (bar.orientation, "Orientation", "Orientation : tous"),
            (bar.gps, "GPS", "GPS : tous"),
            (bar.status, "Statut", "Statut : tous"),
        )
        for combo, idle_text, popup_first in expected:
            assert isinstance(combo, IdleTextComboBox)
            assert combo.currentIndex() == 0
            assert combo.displayed_text() == idle_text
            assert combo.itemText(0) == popup_first
            assert combo.currentText() == popup_first

    def test_displayed_text_follows_selection_and_returns_to_idle_on_reset(
        self, qtbot
    ) -> None:
        bar = FilterBar()
        qtbot.addWidget(bar)
        findings = (
            make_finding("iso_high", Severity.ATTENTION, ("a.jpg",), message="ISO"),
            make_finding("camera_summary", Severity.INFORMATION, ()),
        )
        bar.populate([photo_a(), photo_b(), broken()], findings=findings)
        assert bar.rule.displayed_text() == "Règle"
        assert bar.rule.itemText(0) == "Règle : tous"

        rule_index = bar.rule.findData("iso_high")
        assert rule_index > 0
        bar.rule.setCurrentIndex(rule_index)
        assert bar.rule.displayed_text() == bar.rule.currentText()
        assert bar.rule.displayed_text().startswith("ISO élevé (1)")
        bar.gps.setCurrentIndex(bar.gps.findData("oui"))
        assert bar.gps.displayed_text() == "Oui"

        bar.reset_filters()
        assert bar.rule.displayed_text() == "Règle"
        assert bar.gps.displayed_text() == "GPS"
        assert bar.rule.itemText(0) == "Règle : tous"
        assert bar.gps.itemText(0) == "GPS : tous"

    def test_idle_text_combobox_paints_idle_and_selected_states(self, qtbot) -> None:
        empty = IdleTextComboBox("Règle")
        qtbot.addWidget(empty)
        assert empty.currentIndex() == -1
        assert empty.displayed_text() == ""

        combo = IdleTextComboBox("Règle")
        qtbot.addWidget(combo)
        combo.addItem("Règle : tous", "")
        combo.addItem("ISO élevé (1)", "iso_high")
        combo.resize(160, 30)
        combo.show()
        assert combo.currentIndex() == 0
        assert not combo.grab().isNull()
        combo.setCurrentIndex(1)
        assert combo.displayed_text() == "ISO élevé (1)"
        assert not combo.grab().isNull()

    def test_combo_max_widths_are_applied_individually(self, qtbot) -> None:
        bar = FilterBar()
        qtbot.addWidget(bar)
        expected = {
            "rule": 190,
            "severity": 125,
            "camera": 150,
            "focal": 115,
            "orientation": 132,
            "gps": 68,
            "status": 133,
        }
        assert FilterBar._COMBO_MAX_WIDTHS == expected
        for key, width in expected.items():
            assert getattr(bar, key).maximumWidth() == width

    def test_popup_width_fits_longest_item_for_every_combo(self, qtbot) -> None:
        bar = FilterBar()
        qtbot.addWidget(bar)
        findings = (
            make_finding(
                "metadata_only_files",
                Severity.ATTENTION,
                ("a.jpg",),
                message="Lisible en métadonnées seulement",
            ),
        )
        bar.populate([photo_a(), photo_b(), broken()], findings=findings)
        for combo in bar._combos:
            metrics = QFontMetrics(combo.font())
            widest = max(
                metrics.horizontalAdvance(combo.itemText(i))
                for i in range(combo.count())
            )
            expected = min(
                widest + FilterBar._POPUP_TEXT_MARGIN,
                FilterBar._POPUP_MAX_WIDTH,
            )
            assert combo.view().minimumWidth() == expected
        # Même plafonné à 68 px, le popup GPS affiche « GPS : tous » en entier.
        assert bar.gps.view().minimumWidth() > bar.gps.maximumWidth()

    def test_painted_text_is_elided_when_field_is_too_narrow(self, qtbot) -> None:
        combo = IdleTextComboBox("Règle")
        qtbot.addWidget(combo)
        combo.addItem("Règle : tous", "")
        long_text = rule_label("metadata_only_files") + " (1)"
        combo.addItem(long_text, "metadata_only_files")
        combo.resize(90, 30)
        combo.show()
        combo.setCurrentIndex(1)
        assert combo.displayed_text() == long_text
        elided = combo.painted_text()
        assert elided != long_text
        assert elided.endswith("…")
        combo.resize(800, 30)
        assert combo.painted_text() == long_text
        assert not combo.grab().isNull()

    def test_reset_button_label_and_active_state(self, qtbot) -> None:
        from gui import APP_STYLESHEET

        bar = FilterBar()
        qtbot.addWidget(bar)
        assert bar.reset_button.text() == "Réinitialiser"
        assert bar.reset_button.toolTip() == (
            "Annule les filtres déroulants actifs. "
            "La recherche et les cases cochées dans la colonne « Rejeter » "
            "ne sont pas modifiées."
        )
        assert bar.reset_button.isEnabled() is False
        assert bool(bar.reset_button.property("filterActive")) is False
        assert (
            'QPushButton[filterActive="true"] { color: #ffffff; font-weight: 600; }'
            in APP_STYLESHEET
        )

        bar.populate([photo_a(), photo_b()])
        bar.gps.setCurrentIndex(bar.gps.findData("oui"))
        assert bar.reset_button.isEnabled() is True
        assert bool(bar.reset_button.property("filterActive")) is True

        bar.reset_filters()
        assert bar.reset_button.isEnabled() is False
        assert bool(bar.reset_button.property("filterActive")) is False

    def test_populate_and_reset(self, qtbot) -> None:
        bar = FilterBar()
        qtbot.addWidget(bar)
        findings = (
            make_finding("iso_high", Severity.ATTENTION, ("a.jpg",), message="ISO"),
            make_finding("burst_series", Severity.INFORMATION, ("a.jpg", "b.jpg")),
            make_finding("camera_summary", Severity.INFORMATION, ()),
        )

        bar.populate([photo_a(), photo_b(), broken()], findings=findings)

        rule_texts = [bar.rule.itemText(i) for i in range(bar.rule.count())]
        assert rule_texts[0] == "Règle : tous"
        assert "Anomalies de photo" in rule_texts
        assert "Constats de lot" in rule_texts
        assert any(text.startswith("ISO élevé (1)") for text in rule_texts)
        assert any(text.startswith("Série en rafale (2)") for text in rule_texts)
        assert not any("Appareils identifiés" in text for text in rule_texts)
        header = cast(QStandardItemModel, bar.rule.model()).item(
            rule_texts.index("Anomalies de photo")
        )
        assert header.flags() == Qt.NoItemFlags

        products = [bar.severity.itemData(i) for i in range(1, bar.severity.count())]
        assert products == ["information", "attention", "avertissement", "problematique"]
        assert bar.camera.itemText(bar.camera.findData("—")) == "Aucun appareil"
        assert "Canon EOS R5" in [bar.camera.itemData(i) for i in range(bar.camera.count())]
        focal_values = [bar.focal.itemText(i) for i in range(1, bar.focal.count())]
        assert focal_values == ["Non renseignée", "35 mm", "50 mm"]
        assert bar.orientation.itemText(bar.orientation.findData("—")) == "Non renseignée"
        assert [bar.status.itemData(i) for i in range(1, bar.status.count())] == [
            "conserved",
            "rejected",
            "unusable",
        ]

        assert bar.reset_button.isEnabled() is False
        bar.camera.setCurrentIndex(bar.camera.findData("Nikon Z7"))
        assert bar.reset_button.isEnabled() is True
        bar.reset_filters()
        assert bar.reset_button.isEnabled() is False
        assert all(combo.currentIndex() == 0 for combo in bar._combos)

    def test_camera_choices_merge_case_variants(self, qtbot) -> None:
        bar = FilterBar()
        qtbot.addWidget(bar)
        bar.populate(
            [
                make_photo("a.jpg", camera_make="Canon", camera_model="EOS R5"),
                make_photo("b.jpg", camera_make="CANON", camera_model="EOS R5"),
                make_photo("c.jpg", camera_make="Nikon", camera_model="Z7"),
            ]
        )
        camera_values = [bar.camera.itemData(i) for i in range(1, bar.camera.count())]
        assert camera_values == ["Canon EOS R5", "Nikon Z7"]

    def test_flash_fired_rule_appears_under_photo_anomalies(self, qtbot) -> None:
        bar = FilterBar()
        qtbot.addWidget(bar)
        bar.populate(
            [photo_a()],
            findings=(
                make_finding(
                    "flash_fired",
                    Severity.INFORMATION,
                    ("a.jpg",),
                    message="Flash déclenché lors de la prise de vue.",
                ),
            ),
        )
        rule_texts = [bar.rule.itemText(i) for i in range(bar.rule.count())]
        assert "Anomalies de photo" in rule_texts
        flash_index = next(
            i for i in range(bar.rule.count()) if bar.rule.itemData(i) == "flash_fired"
        )
        assert bar.rule.itemText(flash_index).startswith("Flash déclenché (1)")
        assert flash_index > rule_texts.index("Anomalies de photo")

    def test_search_does_not_enable_reset_and_repopulate_emits_when_choice_disappears(
        self, qtbot
    ) -> None:
        bar = FilterBar()
        qtbot.addWidget(bar)
        bar.populate([photo_a(), photo_b()])

        bar.search.setText("abc")
        assert bar.reset_button.isEnabled() is False

        bar.gps.setCurrentIndex(bar.gps.findData("oui"))
        assert bar.reset_button.isEnabled() is True
        bar.reset_filters()
        assert bar.search.text() == "abc"
        assert bar.gps.currentIndex() == 0

        # Si le choix sélectionné disparaît au repopulate, currentIndexChanged est émis.
        bar.camera.setCurrentIndex(bar.camera.findData("Canon EOS R5"))
        changed: list[int] = []
        bar.camera.currentIndexChanged.connect(changed.append)
        bar.populate([photo_b()], findings=())
        assert bar.camera.currentIndex() == 0
        assert len(changed) == 1

    def test_populate_preserves_current_choice(self, qtbot) -> None:
        bar = FilterBar()
        qtbot.addWidget(bar)
        bar.populate([photo_a()])
        bar.camera.setCurrentIndex(bar.camera.findData("Canon EOS R5"))
        bar.populate([photo_a(), photo_b()])
        assert bar.camera.currentData() == "Canon EOS R5"

    def test_resolved_duplicates_and_hidden_rule_disappearance(self, qtbot) -> None:
        bar = FilterBar()
        qtbot.addWidget(bar)
        dup = make_finding(
            "duplicate_exact",
            Severity.AVERTISSEMENT,
            ("a.jpg", "b.jpg"),
            message="Doublon",
        )
        hidden_only = make_finding("iso_high", Severity.ATTENTION, ("b.jpg",))

        bar.populate(
            [photo_a()],
            findings=(dup, hidden_only),
            hidden_paths={"b.jpg"},
            duplicate_resolved=True,
        )

        texts = [bar.rule.itemText(i) for i in range(bar.rule.count())]
        data = [bar.rule.itemData(i) for i in range(bar.rule.count())]
        assert f"{rule_label('duplicate_exact')} — originaux (1)" in texts
        assert "duplicate_exact" in data
        assert "iso_high" not in data

    def test_unresolved_duplicates_keep_standard_label(self, qtbot) -> None:
        bar = FilterBar()
        qtbot.addWidget(bar)
        finding = make_finding(
            "duplicate_exact",
            Severity.AVERTISSEMENT,
            ("a.jpg", "b.jpg"),
            message="Doublon",
        )

        bar.populate([photo_a(), photo_b()], findings=(finding,))

        texts = [bar.rule.itemText(i) for i in range(bar.rule.count())]
        assert "Doublon binaire exact (2)" in texts
