"""Tests de la génération de rapports (services.report_generator)."""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core import APP_VERSION
from core.models import GpsData, GpsState, PhotoStatus, Severity
from services import report_generator
from services.report_generator import (
    INVENTORY_COLUMNS,
    EquipmentFact,
    EquipmentFacts,
    _csv_bytes,
    _file_timestamp,
    _float_or_empty,
    _int_or_empty,
    _sanitize_name,
    build_html_report,
    build_inventory_csv,
    check_free_space,
    equipment_facts,
    export_bundle,
    narrative_paragraph_1,
    narrative_paragraph_2,
)
from tests.factories import make_finding, make_photo, make_report


class TestHelpers:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("dataset", "dataset"),
            ("Mon Dataset:2024", "Mon Dataset_2024"),
            ("a/b\\c", "a_b_c"),
            ("  nom  ", "nom"),
            ("nom... ", "nom"),
            ("   ", "dataset"),
            ("", "dataset"),
        ],
    )
    def test_sanitize_name(self, raw: str, expected: str) -> None:
        assert _sanitize_name(raw) == expected

    def test_file_timestamp_is_sortable(self) -> None:
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{2}h\d{2}m\d{2}s", _file_timestamp())

    def test_free_space_above_threshold(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            report_generator.shutil,
            "disk_usage",
            lambda _path: SimpleNamespace(free=report_generator.MIN_FREE_SPACE_BYTES + 1),
        )
        assert check_free_space(Path(".")) is True

    def test_free_space_below_threshold(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            report_generator.shutil,
            "disk_usage",
            lambda _path: SimpleNamespace(free=report_generator.MIN_FREE_SPACE_BYTES - 1),
        )
        assert check_free_space(Path(".")) is False

    def test_free_space_error_is_not_blocking(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def failing(_path):
            raise OSError("inaccessible")

        monkeypatch.setattr(report_generator.shutil, "disk_usage", failing)
        assert check_free_space(Path(".")) is True

    @pytest.mark.parametrize(
        ("value", "expected"),
        [(None, ""), (0, "0"), (12, "12")],
    )
    def test_int_or_empty(self, value: int | None, expected: str) -> None:
        assert _int_or_empty(value) == expected

    @pytest.mark.parametrize(
        ("value", "expected"),
        [(None, ""), (35.0, "35"), (35.5, "35.5"), (0.005, "0.005")],
    )
    def test_float_or_empty(self, value: float | None, expected: str) -> None:
        assert _float_or_empty(value) == expected

    def test_csv_bytes_with_bom_and_crlf(self) -> None:
        data = _csv_bytes(("a", "b"), (("x,y", 'z"w'),), with_bom=True)
        assert data.startswith(b"\xef\xbb\xbf")
        assert b"\r\n" in data
        assert b'"x,y"' in data
        assert b'"z""w"' in data

    def test_csv_bytes_without_bom(self) -> None:
        assert not _csv_bytes(("a",), (), with_bom=False).startswith(b"\xef\xbb\xbf")


class TestNarrativeParagraph1:
    def test_single_cohort_and_rejected_count(self) -> None:
        report = make_report(
            photos=(
                make_photo("a.jpg", datetime_original=datetime(2024, 1, 1, 10, 0, 0)),
                make_photo("b.jpg", datetime_original=datetime(2024, 1, 1, 10, 0, 30)),
                make_photo("c.jpg", datetime_original=datetime(2024, 1, 1, 10, 1, 30)),
            )
        )
        text = narrative_paragraph_1(
            report, {"a.jpg": PhotoStatus.REJECTED.value}
        )
        assert text == (
            "Plage temporelle\n"
            "    3 photographies : 01/01/2024 10:00 → 10:01 (2 min).\n"
            "1 photo est rejetée."
        )

    def test_plural_rejected_count(self) -> None:
        report = make_report(
            photos=(
                make_photo("a.jpg", datetime_original=datetime(2024, 1, 1, 10, 0)),
                make_photo("b.jpg", datetime_original=datetime(2024, 1, 1, 10, 1)),
            )
        )
        statuses = {
            "a.jpg": PhotoStatus.REJECTED.value,
            "b.jpg": PhotoStatus.REJECTED.value,
        }
        assert narrative_paragraph_1(report, statuses) == (
            "Plage temporelle\n"
            "    2 photographies : 01/01/2024 10:00:00 → 10:01:00 (60 s).\n"
            "2 photos sont rejetées."
        )

    def test_single_dated_photo_is_displayed(self) -> None:
        report = make_report(
            photos=(make_photo("a.jpg", datetime_original=datetime(2024, 1, 1, 10, 0)),)
        )
        assert narrative_paragraph_1(report, {}) == (
            "Plage temporelle\n"
            "    1 photographie : 01/01/2024 10:00."
        )

    def test_undated_only_report_displays_placeholder(self) -> None:
        report = make_report(photos=(make_photo("a.jpg"), make_photo("b.jpg")))
        assert narrative_paragraph_1(report, {}) == (
            "Plage temporelle\n"
            "    Aucune information temporelle disponible."
        )

    def test_undated_only_report_with_rejected_keeps_tail_line(self) -> None:
        report = make_report(photos=(make_photo("a.jpg"), make_photo("b.jpg")))
        statuses = {
            "a.jpg": PhotoStatus.REJECTED.value,
            "b.jpg": PhotoStatus.REJECTED.value,
        }
        assert narrative_paragraph_1(report, statuses) == (
            "Plage temporelle\n"
            "    Aucune information temporelle disponible.\n"
            "2 photos sont rejetées."
        )

    def test_all_suspicious_dates_keep_header_with_indented_warning(self) -> None:
        report = make_report(
            photos=(make_photo("old.jpg", datetime_original=datetime(2000, 1, 1, 10, 0)),)
        )
        assert narrative_paragraph_1(report, {}, today=date(2026, 12, 31)) == (
            "Plage temporelle\n"
            "    1 date suspecte ignorée : 01/01/2000."
        )

    def test_distinct_aware_and_naive_cohorts(self) -> None:
        report = make_report(
            photos=(
                make_photo(
                    "aware1.jpg",
                    datetime_original=datetime(2024, 1, 1, 10, 0, tzinfo=UTC),
                ),
                make_photo(
                    "aware2.jpg",
                    datetime_original=datetime(2024, 1, 1, 10, 5, tzinfo=UTC),
                ),
                make_photo("naive1.jpg", datetime_original=datetime(2024, 1, 1, 9, 0)),
                make_photo("naive2.jpg", datetime_original=datetime(2024, 1, 1, 9, 5)),
                make_photo("sans-date.jpg"),
            )
        )
        text = narrative_paragraph_1(report, {})
        assert text == (
            "Plage temporelle\n"
            "    Fuseaux mixtes (2 sans / 2 avec).\n"
            "1 photographie sans date."
        )

    def test_sessions_suspicious_dates_and_undated(self) -> None:
        report = make_report(
            photos=(
                make_photo("a.jpg", datetime_original=datetime(2026, 5, 16, 8, 0)),
                make_photo("b.jpg", datetime_original=datetime(2026, 5, 16, 8, 20)),
                make_photo("c.jpg", datetime_original=datetime(2026, 5, 16, 8, 40)),
                make_photo("d.jpg", datetime_original=datetime(2026, 5, 16, 9, 0)),
                make_photo("e.jpg", datetime_original=datetime(2026, 5, 16, 10, 0)),
                make_photo("f.jpg", datetime_original=datetime(2026, 5, 16, 11, 30)),
                make_photo("old.jpg", datetime_original=datetime(2000, 1, 1, 10, 0)),
                make_photo("future.jpg", datetime_original=datetime(2027, 1, 2, 10, 0)),
                make_photo("undated.jpg"),
            )
        )
        text = narrative_paragraph_1(report, {}, today=date(2026, 12, 31))
        assert text == (
            "Plage temporelle\n"
            "    Session 1 · 5 photographies : 16/05/2026 08:00 → 10:00 (2 h).\n"
            "    Session 2 · 1 photographie : 16/05/2026 11:30.\n"
            "1 photographie sans date. "
            "2 dates suspectes ignorées."
        )

    def test_each_session_has_its_own_indented_line(self) -> None:
        report = make_report(
            photos=(
                make_photo("a.jpg", datetime_original=datetime(2024, 1, 1, 10, 0)),
                make_photo("b.jpg", datetime_original=datetime(2024, 1, 1, 10, 31)),
            )
        )
        assert narrative_paragraph_1(report, {}) == (
            "Plage temporelle\n"
            "    Session 1 · 1 photographie : 01/01/2024 10:00.\n"
            "    Session 2 · 1 photographie : 01/01/2024 10:31."
        )

    def test_old_outlier_does_not_create_huge_duration(self) -> None:
        report = make_report(
            photos=(
                make_photo("old.jpg", datetime_original=datetime(2000, 1, 1, 10, 0)),
                make_photo("a.jpg", datetime_original=datetime(2024, 1, 1, 10, 0)),
                make_photo("b.jpg", datetime_original=datetime(2024, 1, 1, 10, 20)),
            )
        )
        text = narrative_paragraph_1(report, {}, today=date(2026, 12, 31))
        assert "durée totale" not in text
        assert text == (
            "Plage temporelle\n"
            "    2 photographies : 01/01/2024 10:00 → 10:20 (20 min).\n"
            "1 date suspecte ignorée : 01/01/2000."
        )


class TestEquipmentFacts:
    def test_facts_are_structured_by_family_and_coverage(self) -> None:
        report = make_report(
            photos=(
                make_photo(
                    "a.jpg",
                    camera_make="FUJIFILM",
                    camera_model="X-M1",
                    lens_model="XF 18-55",
                    focal_length_mm=4.0,
                    aperture_f=1.8,
                    iso=20,
                    exposure_time_s=1 / 3,
                ),
                make_photo(
                    "b.jpg",
                    camera_make="Canon",
                    camera_model="EOS 5D",
                    lens_model="EF 24-70",
                    focal_length_mm=200.0,
                    aperture_f=9.0,
                    iso=6400,
                    exposure_time_s=1 / 3096,
                ),
                make_photo("c.jpg"),
            )
        )
        assert equipment_facts(report) == EquipmentFacts(
            described=2,
            total=3,
            equipment=(
                EquipmentFact(
                    label="Appareils",
                    value="FUJIFILM X-M1 · Canon EOS 5D",
                    covered=2,
                    total=3,
                ),
                EquipmentFact(
                    label="Objectifs",
                    value="2 objectifs renseignés",
                    covered=2,
                    total=3,
                ),
                EquipmentFact(
                    label="Focales",
                    value="4\u00a0mm → 200\u00a0mm",
                    covered=2,
                    total=3,
                ),
            ),
            exposure=(
                EquipmentFact(
                    label="Ouvertures",
                    value="f/1,8 → f/9",
                    covered=2,
                    total=3,
                ),
                EquipmentFact(
                    label="Sensibilités",
                    value="20\u00a0ISO → 6400\u00a0ISO",
                    covered=2,
                    total=3,
                ),
                EquipmentFact(
                    label="Vitesses",
                    value="1/3096\u00a0s → 1/3\u00a0s",
                    covered=2,
                    total=3,
                ),
            ),
        )

    def test_no_metadata_returns_none(self) -> None:
        assert equipment_facts(make_report(photos=(make_photo(),))) is None

    def test_single_values_use_singular_labels(self) -> None:
        report = make_report(
            photos=(
                make_photo(
                    "a.jpg",
                    camera_make="Canon",
                    camera_model="EOS R5",
                    lens_model="RF 24-105",
                    focal_length_mm=35.0,
                    aperture_f=8.0,
                    iso=100,
                    exposure_time_s=0.004,
                ),
                make_photo(
                    "b.jpg",
                    camera_make="Canon",
                    camera_model="EOS R5",
                    lens_model="RF 24-105",
                    focal_length_mm=35.0,
                    aperture_f=8.0,
                    iso=100,
                    exposure_time_s=0.004,
                ),
            )
        )
        facts = equipment_facts(report)
        assert facts is not None
        assert facts.described == facts.total == 2
        assert [fact.label for fact in facts.equipment] == [
            "Appareil",
            "Objectif",
            "Focale",
        ]
        assert [fact.value for fact in facts.equipment] == [
            "Canon EOS R5",
            "un seul objectif renseigné",
            "35\u00a0mm",
        ]
        assert [fact.label for fact in facts.exposure] == [
            "Ouverture",
            "Sensibilité",
            "Vitesse",
        ]
        assert all(fact.covered == fact.total == 2 for fact in (*facts.equipment, *facts.exposure))

    def test_html_report_renders_exposure_only_sheet(self) -> None:
        report = make_report(
            photos=(
                make_photo(
                    "a.jpg",
                    camera_make="FUJIFILM",
                    camera_model="X-M1",
                    lens_model="XF 18-55",
                    focal_length_mm=4.0,
                    aperture_f=1.8,
                    iso=20,
                    exposure_time_s=1 / 3,
                ),
                make_photo(
                    "b.jpg",
                    camera_make="Canon",
                    camera_model="EOS 5D",
                    focal_length_mm=200.0,
                    aperture_f=9.0,
                    iso=6400,
                    exposure_time_s=1 / 3096,
                ),
                make_photo("c.jpg"),
            )
        )
        html = build_html_report(report, {})
        assert '<section id="synthese">' not in html
        dashboard = html[html.index('<section id="tableau-de-bord">'):]
        dashboard_body = dashboard.split("</section>", 1)[0]
        assert '<div class="equipment">' in dashboard_body
        assert (
            '<h3 class="equip-group">Information d\u2019exposition</h3>'
            in dashboard_body
        )
        assert "<strong>Équipement et exposition</strong>" not in dashboard_body
        assert '<p class="equip-title">' not in dashboard_body
        assert "2 photographies sur 3 disposent de métadonnées" not in dashboard_body
        assert '<h3 class="equip-group">Équipement</h3>' not in dashboard_body
        assert 'class="fact-cov"' not in html
        assert "<dt>Appareils" not in html
        assert "<dt>Focales" not in html
        assert '<div class="levelbar expo-bar" aria-hidden="true"></div>' in dashboard_body
        assert "expo-seg" not in dashboard_body
        assert dashboard_body.count('<div class="expo-card"') == 3
        assert (
            '<div class="expo-card" '
            'title="2 photographies renseignées sur 3">'
            '<div class="expo-head">'
            '<span class="expo-label">Ouvertures</span>'
            '<span class="expo-count">2</span>'
            '<span class="expo-share">66,7\u00a0%</span>'
            "</div>"
            '<div class="expo-value">f/1,8 → f/9</div></div>'
        ) in dashboard_body
        assert '<span class="expo-label">Sensibilités</span>' in dashboard_body
        assert '<div class="expo-value">20\u00a0ISO → 6400\u00a0ISO</div>' in dashboard_body
        assert '<span class="expo-label">Vitesses</span>' in dashboard_body

    def test_full_coverage_exposure_shows_ratio(self) -> None:
        report = make_report(
            photos=(
                make_photo(
                    "a.jpg",
                    camera_make="Canon",
                    camera_model="EOS R5",
                    aperture_f=8.0,
                ),
                make_photo(
                    "b.jpg",
                    camera_make="Canon",
                    camera_model="EOS R5",
                    aperture_f=8.0,
                ),
            )
        )
        html = build_html_report(report, {})
        dashboard = html[html.index('<section id="tableau-de-bord">'):]
        dashboard_body = dashboard.split("</section>", 1)[0]
        assert (
            '<h3 class="equip-group">Information d\u2019exposition</h3>'
            in dashboard_body
        )
        assert '<div class="expo-card"' in dashboard_body
        assert '<span class="expo-count">2</span>' in dashboard_body
        assert '<span class="expo-label">Ouverture</span>' in dashboard_body
        assert '<span class="expo-share">100\u00a0%</span>' in dashboard_body
        assert "<dt>Appareil</dt>" not in dashboard_body
        assert "disposent de métadonnées" not in dashboard_body
        assert 'class="fact-cov"' not in html

    def test_no_exposure_facts_omits_equipment_sheet(self) -> None:
        report = make_report(
            photos=(
                make_photo(
                    "a.jpg", camera_make="Canon", camera_model="EOS R5"
                ),
            )
        )
        html = build_html_report(report, {})
        assert '<div class="equipment">' not in html
        assert '<h3 class="equip-group">Information d\u2019exposition</h3>' not in html
        assert "<h3>Photographies par niveau</h3>" not in html


class TestNarrativeParagraph2:
    def test_no_metadata_returns_none(self) -> None:
        assert narrative_paragraph_2(make_report(photos=(make_photo(),))) is None

    def test_invalid_numeric_metadata_is_ignored(self) -> None:
        valid = make_photo(
            "camera.jpg", camera_make="Canon", camera_model="EOS R5"
        )
        invalid = (
            make_photo("none.jpg"),
            make_photo(
                "zero.jpg",
                focal_length_mm=0.0,
                aperture_f=0.0,
                iso=0,
                exposure_time_s=0.0,
            ),
            make_photo(
                "negative.jpg",
                focal_length_mm=-35.0,
                aperture_f=-2.8,
                iso=-100,
                exposure_time_s=-0.004,
            ),
            make_photo(
                "nan.jpg",
                focal_length_mm=float("nan"),
                aperture_f=float("nan"),
                exposure_time_s=float("nan"),
            ),
            make_photo(
                "inf.jpg",
                focal_length_mm=float("inf"),
                aperture_f=float("inf"),
                exposure_time_s=float("inf"),
            ),
            make_photo(
                "bool.jpg",
                focal_length_mm=True,
                aperture_f=True,
                iso=True,
                exposure_time_s=True,
            ),
        )
        report = make_report(photos=(valid, *invalid))

        text = narrative_paragraph_2(report)
        assert text is not None
        assert "Un seul modèle de caméra" in text
        assert all(
            fragment not in text
            for fragment in ("focale", "ouverture", "sensibilité", "vitesse")
        )

    def test_single_camera_single_lens_and_ranges(self) -> None:
        report = make_report(
            photos=(
                make_photo(
                    "a.jpg",
                    camera_make="Canon",
                    camera_model="Canon EOS R5",
                    lens_model="RF 24-70mm",
                    focal_length_mm=35.0,
                    aperture_f=8.0,
                    iso=100,
                    exposure_time_s=0.004,
                ),
                make_photo(
                    "b.jpg",
                    camera_make="Canon",
                    camera_model="EOS R5",
                    lens_model="RF 24-70mm",
                    focal_length_mm=35.0,
                    aperture_f=8.0,
                    iso=200,
                    exposure_time_s=0.008,
                ),
            )
        )
        text = narrative_paragraph_2(report)
        assert text is not None
        assert "Un seul modèle de caméra a été utilisé" in text
        assert "un seul objectif" in text
        assert "35,\u00a0mm" in text or "35\u00a0mm" in text
        assert "f/8" in text
        assert "100 à 200\u00a0ISO" in text
        assert "1/250\u00a0s" in text and "1/125\u00a0s" in text

    def test_partial_metadata_is_announced(self) -> None:
        report = make_report(
            photos=(
                make_photo("a.jpg", camera_make="Canon", camera_model="EOS R5"),
                make_photo("b.jpg", camera_make="Canon", camera_model="EOS R5"),
                make_photo("c.jpg"),
            )
        )
        text = narrative_paragraph_2(report)
        assert text is not None
        assert text.startswith("Sur les 3 photographies analysées, 2 disposent")

    def test_multiple_cameras_and_lenses_single_focal(self) -> None:
        report = make_report(
            photos=(
                make_photo(
                    "a.jpg",
                    camera_make="Canon",
                    camera_model="EOS R5",
                    lens_model="RF 24-70",
                    focal_length_mm=35.0,
                ),
                make_photo(
                    "b.jpg",
                    camera_make="Nikon",
                    camera_model="D850",
                    lens_model="AF-S 50",
                    focal_length_mm=35.0,
                ),
            )
        )
        text = narrative_paragraph_2(report)
        assert text is not None
        assert "2 modèles de caméra" in text
        assert "2 objectifs, tous à la focale" in text

    def test_focal_without_lens(self) -> None:
        report = make_report(
            photos=(make_photo("a.jpg", focal_length_mm=50.0),)
        )
        text = narrative_paragraph_2(report)
        assert text is not None
        assert "une seule focale observée" in text

    def test_several_focals_without_lens(self) -> None:
        report = make_report(
            photos=(
                make_photo("a.jpg", focal_length_mm=35.0),
                make_photo("b.jpg", focal_length_mm=50.0),
            )
        )
        text = narrative_paragraph_2(report)
        assert text is not None
        assert "focales de 35" in text and "à 50" in text

    def test_camera_only(self) -> None:
        report = make_report(
            photos=(
                make_photo("a.jpg", camera_make="Canon", camera_model="EOS R5"),
            )
        )
        text = narrative_paragraph_2(report)
        assert text is not None
        assert "Un seul modèle de caméra" in text

    def test_partial_camera_coverage_is_scoped(self) -> None:
        report = make_report(
            photos=(
                make_photo("a.jpg", camera_make="Canon", camera_model="EOS R5"),
                make_photo("b.jpg", camera_make="Canon", camera_model="EOS R5"),
                make_photo("c.jpg"),
            )
        )
        text = narrative_paragraph_2(report)
        assert text is not None
        assert "Un seul modèle de caméra a été utilisé" not in text
        assert "Un seul modèle de caméra renseigné" in text
        assert "2 photographies renseignées sur 3" in text
        assert "métadonnées d'exposition exploitables" not in text

    def test_partial_multiple_cameras_are_scoped(self) -> None:
        report = make_report(
            photos=(
                make_photo("a.jpg", camera_make="Canon", camera_model="EOS R5"),
                make_photo("b.jpg", camera_make="Nikon", camera_model="D850"),
                make_photo("c.jpg"),
            )
        )
        text = narrative_paragraph_2(report)
        assert text is not None
        assert "2 modèles de caméra ont été utilisés" not in text
        assert "2 modèles de caméra renseignés" in text
        assert "2 photographies renseignées sur 3" in text

    def test_single_exposure_photo_announces_coverage(self) -> None:
        report = make_report(
            photos=(
                make_photo("a.jpg", aperture_f=8.0),
                make_photo("b.jpg"),
            )
        )
        text = narrative_paragraph_2(report)
        assert text is not None
        assert "l'ouverture est de f/8 (1 photographie renseignée sur 2)" in text
        assert "métadonnées d'exposition exploitables" not in text

    def test_partial_equal_exposure_values_keep_per_clause_coverage(self) -> None:
        report = make_report(
            photos=(
                make_photo(
                    "a.jpg",
                    aperture_f=8.0,
                    iso=100,
                    exposure_time_s=0.004,
                ),
                make_photo(
                    "b.jpg",
                    aperture_f=8.0,
                    iso=100,
                    exposure_time_s=0.004,
                ),
                make_photo("c.jpg"),
            )
        )
        html = build_html_report(report, {}, max_rows=100)
        assert "toutes les photographies" not in html
        assert html.count("2 photographies renseignées sur 3") >= 3

    def test_lens_focals_are_not_mixed_with_global_focals(self) -> None:
        report = make_report(
            photos=(
                make_photo("a.jpg", lens_model="RF 24-70", focal_length_mm=35.0),
                make_photo("b.jpg", lens_model="RF 24-70", focal_length_mm=35.0),
                make_photo("c.jpg", focal_length_mm=50.0),
            )
        )
        text = narrative_paragraph_2(report)
        assert text is not None
        assert "un seul objectif, focales" not in text
        assert "un seul objectif, à la focale" not in text
        assert "un seul objectif renseigné (2 photographies renseignées sur 3)" in text
        assert "focales de 35" in text and "à 50" in text


class TestInventoryCsv:
    def test_header_and_row_values(self) -> None:
        report = make_report(
            photos=(
                make_photo(
                    "a.jpg",
                    size_bytes=123,
                    camera_make="Canon",
                    camera_model="EOS R5",
                    focal_length_mm=35.0,
                    aperture_f=8.0,
                    iso=400,
                    exposure_time_s=0.004,
                    datetime_original=datetime(2024, 1, 26, 23, 5, 13),
                    gps=GpsData(48.0, 2.0),
                    gps_state=GpsState.OK,
                    white_balance="Auto",
                    flash_fired=True,
                ),
                make_photo("b.jpg", flash_fired=False),
                make_photo("c.jpg", flash_fired=None),
            ),
            findings=(
                make_finding("iso_high", Severity.ATTENTION, ("a.jpg",)),
                make_finding("iso_high", Severity.ATTENTION, ("a.jpg",)),
                make_finding("aperture_high", Severity.ATTENTION, ("a.jpg",)),
            ),
        )
        data = build_inventory_csv(report, {"a.jpg": PhotoStatus.KEPT.value})
        assert data.startswith(b"\xef\xbb\xbf")

        reader = csv.reader(io.StringIO(data.decode("utf-8-sig")))
        rows = list(reader)
        assert len(INVENTORY_COLUMNS) == 28
        assert rows[0] == list(INVENTORY_COLUMNS)
        header = rows[0]
        a_row = dict(zip(header, rows[1], strict=True))
        b_row = dict(zip(header, rows[2], strict=True))
        c_row = dict(zip(header, rows[3], strict=True))

        assert a_row["relative_path"] == "a.jpg"
        assert a_row["size_bytes"] == "123"
        assert a_row["format"] == "JPEG"
        assert a_row["camera_make"] == "Canon"
        assert a_row["focal_length_mm"] == "35"
        assert a_row["aperture_f"] == "8"
        assert a_row["iso"] == "400"
        assert a_row["exposure_time_s"] == "0.004"
        assert a_row["datetime_original"] == "2024-01-26T23:05:13"
        assert a_row["has_gps"] == "true"
        assert a_row["white_balance"] == "Auto"
        assert a_row["flash_fired"] == "true"
        assert a_row["status"] == PhotoStatus.KEPT.value
        assert a_row["findings"] == "iso_high;aperture_high"

        assert b_row["status"] == PhotoStatus.TO_REVIEW.value
        assert b_row["has_gps"] == "false"
        assert b_row["flash_fired"] == "false"
        assert b_row["findings"] == ""
        assert c_row["flash_fired"] == ""
        assert c_row["status"] == PhotoStatus.TO_REVIEW.value


class TestHtmlReport:
    def test_html_contains_sections_and_narratives(self) -> None:
        report = make_report(
            photos=(make_photo("a.jpg"),),
            findings=(make_finding("iso_high", Severity.ATTENTION, ("a.jpg",)),),
        )
        html = build_html_report(report, {"a.jpg": PhotoStatus.KEPT.value})
        assert html.startswith("<!DOCTYPE html>")
        assert "Rapport — dataset" in html
        assert "Les coordonnées GPS sont exclues" in html
        assert "ISO élevé" in html
        assert "a.jpg" in html
        assert "Conservée" in html
        assert "Photogrammetry Dataset Analyser" in html


class TestExportBundle:
    def test_bundle_writes_html_json_and_inventory(self, tmp_path: Path) -> None:
        report = make_report(
            photos=(make_photo("a.jpg"), make_photo("b.jpg")),
            findings=(make_finding("iso_high", Severity.ATTENTION, ("a.jpg",)),),
            default_dataset_name="Mon Dataset:2024",
        )
        statuses = {"a.jpg": PhotoStatus.KEPT.value}
        output = tmp_path / "exports"
        config = {"report": {"html_table_max_rows": 1}}

        result = export_bundle(report, statuses, output, config)

        assert result.html_file.is_file()
        assert result.json_file.is_file()
        assert result.inventory_file is not None and result.inventory_file.is_file()
        assert result.html_file.name.startswith("report_Mon Dataset_2024_")
        assert result.inventory_file.name.startswith("inventaire_Mon Dataset_2024_")
        assert result.truncated_rows == 1
        assert result.total_rows == 2
        assert "1 lignes sur 2" in result.html_file.read_text(encoding="utf-8")

        payload = json.loads(result.json_file.read_text(encoding="utf-8"))
        assert payload["app_version"] == APP_VERSION
        assert len(payload["photos"]) == 2
        assert payload["export_options"]["include_inventory_csv"] is True

    def test_bundle_html_note_depends_on_preparation(self, tmp_path: Path) -> None:
        report = make_report(photos=(make_photo("a.jpg"),))
        without_preparation = export_bundle(report, {}, tmp_path / "sans_prep", {})
        html_without = without_preparation.html_file.read_text(encoding="utf-8")
        assert "Ce rapport enregistre l’état du tri" in html_without
        assert "3. Appliquer les rejets et renommer" in html_without

        with_preparation = export_bundle(
            report,
            {},
            tmp_path / "avec_prep",
            {},
            preparation_applied=True,
        )
        html_with = with_preparation.html_file.read_text(encoding="utf-8")
        assert "Ce rapport enregistre l’état du tri" not in html_with
        assert '<p class="report-note">' not in html_with

    def test_inventory_can_be_disabled(self, tmp_path: Path) -> None:
        report = make_report(photos=(make_photo("a.jpg"),))
        result = export_bundle(
            report,
            {},
            tmp_path,
            {"report": {"html_table_max_rows": 100}},
            include_inventory=False,
        )
        assert result.inventory_file is None
        assert result.json_file.is_file()
        payload = json.loads(result.json_file.read_text(encoding="utf-8"))
        assert payload["export_options"]["include_inventory_csv"] is False

    def test_json_can_be_disabled(self, tmp_path: Path) -> None:
        report = make_report(photos=(make_photo("a.jpg"),))
        html_only = tmp_path / "html_seul"
        result = export_bundle(
            report,
            {},
            html_only,
            {},
            include_inventory=False,
            include_json=False,
        )
        assert result.html_file.is_file()
        assert result.json_file is None
        assert result.inventory_file is None
        assert sorted(path.name for path in html_only.iterdir()) == [
            result.html_file.name
        ]

        csv_kept = export_bundle(
            report,
            {},
            tmp_path / "html_csv",
            {},
            include_json=False,
        )
        assert csv_kept.html_file.is_file()
        assert csv_kept.json_file is None
        assert csv_kept.inventory_file is not None
        assert csv_kept.inventory_file.is_file()
        assert sorted(path.name for path in (tmp_path / "html_csv").iterdir()) == [
            csv_kept.inventory_file.name,
            csv_kept.html_file.name,
        ]

    def test_output_directory_is_created(self, tmp_path: Path) -> None:
        report = make_report()
        output = tmp_path / "a" / "b"
        export_bundle(report, {}, output, {})
        assert output.is_dir()

    def test_bundle_fsyncs_each_replaced_file_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[tuple[str, Path]] = []
        real_replace = report_generator.os.replace

        def spy_replace(src: Any, dst: Any) -> None:
            events.append(("replace", Path(dst)))
            real_replace(src, dst)

        def spy_fsync(path: Path) -> None:
            events.append(("fsync", Path(path)))

        monkeypatch.setattr(report_generator.os, "replace", spy_replace)
        monkeypatch.setattr(
            report_generator, "fsync_directory", spy_fsync, raising=False
        )
        report = make_report(photos=(make_photo("a.jpg"),))
        output = tmp_path / "exports"
        result = export_bundle(report, {}, output, {})
        expected: list[tuple[str, Path]] = []
        for target in (result.html_file, result.json_file, result.inventory_file):
            assert target is not None
            expected.extend([("replace", target), ("fsync", target.parent)])
        assert events == expected

    def test_bundle_docstring_documents_per_file_atomicity(self) -> None:
        doc = (report_generator._write_bundle_atomically.__doc__ or "").lower()
        assert "par fichier" in doc
        assert "rollback" in doc
        assert "multi-fichiers" in doc

    def test_bundle_names_use_shared_second_timestamp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            report_generator, "_file_timestamp", lambda: "2026-12-25_12h54m44s"
        )
        report = make_report(
            photos=(make_photo("a.jpg"),),
            default_dataset_name="Mon Dataset:2024",
        )
        result = export_bundle(report, {}, tmp_path, {})

        assert result.html_file.name == (
            "report_Mon Dataset_2024_2026-12-25_12h54m44s.html"
        )
        assert result.json_file.name == (
            "report_Mon Dataset_2024_2026-12-25_12h54m44s.json"
        )
        assert result.inventory_file is not None
        assert result.inventory_file.name == (
            "inventaire_Mon Dataset_2024_2026-12-25_12h54m44s.csv"
        )

    def test_bundle_exports_at_distinct_timestamps_coexist(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stamps = iter(("2026-12-25_12h54m44s", "2026-12-25_12h54m45s"))
        monkeypatch.setattr(report_generator, "_file_timestamp", lambda: next(stamps))
        report = make_report(
            photos=(make_photo("a.jpg"),), default_dataset_name="dataset"
        )

        first = export_bundle(report, {}, tmp_path, {})
        first_html = first.html_file.read_text(encoding="utf-8")
        second = export_bundle(report, {}, tmp_path, {})

        assert first.html_file != second.html_file
        assert first.html_file.is_file() and first.json_file.is_file()
        assert first.inventory_file is not None and first.inventory_file.is_file()
        assert first.html_file.read_text(encoding="utf-8") == first_html
        assert second.html_file.name == "report_dataset_2026-12-25_12h54m45s.html"
        assert sorted(path.name for path in tmp_path.iterdir()) == [
            "inventaire_dataset_2026-12-25_12h54m44s.csv",
            "inventaire_dataset_2026-12-25_12h54m45s.csv",
            "report_dataset_2026-12-25_12h54m44s.html",
            "report_dataset_2026-12-25_12h54m44s.json",
            "report_dataset_2026-12-25_12h54m45s.html",
            "report_dataset_2026-12-25_12h54m45s.json",
        ]

    def test_bundle_replaces_files_with_same_timestamp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            report_generator, "_file_timestamp", lambda: "2026-12-25_12h54m44s"
        )
        first_report = make_report(
            photos=(make_photo("a.jpg"),), default_dataset_name="dataset"
        )
        second_report = make_report(
            photos=(make_photo("b.jpg"), make_photo("c.jpg")),
            default_dataset_name="dataset",
        )

        first = export_bundle(first_report, {}, tmp_path, {})
        assert first.inventory_file is not None
        second = export_bundle(second_report, {}, tmp_path, {})

        assert second.html_file == first.html_file
        assert second.json_file == first.json_file
        assert second.inventory_file == first.inventory_file
        assert sorted(path.name for path in tmp_path.iterdir()) == [
            "inventaire_dataset_2026-12-25_12h54m44s.csv",
            "report_dataset_2026-12-25_12h54m44s.html",
            "report_dataset_2026-12-25_12h54m44s.json",
        ]
        payload = json.loads(second.json_file.read_text(encoding="utf-8"))
        assert len(payload["photos"]) == 2
