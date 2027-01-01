"""Tests du rendu HTML du rapport (services.report_html)."""

from __future__ import annotations

import re
from datetime import datetime

import pytest

from core.models import (
    GpsData,
    GpsState,
    Orientation,
    PhotoStatus,
    ReadResult,
    Severity,
)
from services.report_generator import build_html_report, equipment_facts
from services.report_html import (
    ALL_KINDS,
    NONE_LEVEL,
    TIMELINE_TICK_LIMIT,
    UNREADABLE_SCROLL_THRESHOLD,
    UNSPECIFIED,
    UNSPECIFIED_TOKEN,
    _format_equipment_html,
    _render_narratives,
    _row_html,
    _section_timeline,
    _stat_card,
    _volume_text,
    build_extra_groups,
    build_rows,
    esc,
    group_token,
    render_html_report,
)
from tests.factories import (
    make_dated_photos,
    make_finding,
    make_photo,
    make_report,
    make_summary,
)


def _summary_cards_by_key(html: str) -> dict[str, str]:
    """Découpe les cartes du tableau de bord, indexées par ``data-card``."""
    start = html.index('<div class="cards summary-cards">')
    end = html.index("</section>", start)
    parts = html[start:end].split('<div class="card stat" data-card="')[1:]
    return {part.split('"', 1)[0]: part for part in parts}


def _rich_summary_report():
    a = make_photo(
        "a.jpg",
        camera_make="Canon",
        camera_model="EOS R5",
        lens_model="RF24-105",
        focal_length_mm=35.0,
        format="JPEG",
        datetime_original=datetime(2026, 1, 1, 10, 0),
        gps=GpsData(48.0, 2.0),
        gps_state=GpsState.OK,
        aperture_f=2.8,
        iso=100,
        exposure_time_s=0.01,
    )
    b = make_photo(
        "b.jpg",
        camera_make="Nikon",
        camera_model="Z7",
        lens_model="Z24-70",
        focal_length_mm=50.0,
        format="PNG",
        datetime_original=datetime(2026, 1, 1, 10, 5),
        gps_state=GpsState.INCOMPLETE,
    )
    c = make_photo(
        "c.jpg",
        read_result=ReadResult.UNREADABLE,
        camera_make=None,
        camera_model=None,
        lens_model=None,
        focal_length_mm=None,
        datetime_original=None,
        format=None,
    )
    summary = make_summary(
        total_files_detected=5,
        images_supported=3,
        non_image_files_ignored=2,
        unreadable_files=1,
        total_volume_bytes=3 * 1024 * 1024,
    )
    findings = (
        make_finding("unreadable_file", Severity.PROBLEMATIQUE, ("c.jpg",)),
        make_finding("duplicate_exact", Severity.AVERTISSEMENT, ("a.jpg", "b.jpg")),
        make_finding("iso_high", Severity.ATTENTION, ("a.jpg",)),
        make_finding("camera_summary", Severity.INFORMATION, ()),
    )
    return make_report(
        photos=(a, b, c),
        findings=findings,
        summary=summary,
        ignored_files=("notes.txt", "thumbs.db"),
    )


class TestVolumeText:
    def test_adaptive_units(self) -> None:
        assert _volume_text(1024) == "1,0\u00a0Ko"
        assert _volume_text(1024 ** 2) == "1,0\u00a0Mo"
        assert _volume_text(1024 ** 3) == "1,00\u00a0Go"


class TestEscaping:
    def test_esc_escapes_markup_and_quotes(self) -> None:
        assert esc('<b class="x">&') == "&lt;b class=&quot;x&quot;&gt;&amp;"

    def test_esc_handles_non_text_values(self) -> None:
        assert esc(12) == "12"
        assert esc(None) == "None"


class TestGroupToken:
    def test_none_uses_empty_token(self) -> None:
        assert group_token(None) == UNSPECIFIED_TOKEN
        assert group_token(UNSPECIFIED_TOKEN) != group_token(None)

    def test_tuple_is_json_encoded(self) -> None:
        assert group_token((6000, 4000)) == "[6000,4000]"

    def test_tokens_are_injective_across_types_and_pipe_delimiters(self) -> None:
        assert group_token((6000, 4000)) != group_token("6000|4000")
        assert group_token(("a|b", "c")) != group_token(("a", "b|c"))
        assert group_token((6000, 4000)) != group_token(("6000", "4000"))
        assert group_token(1) != group_token(True)
        assert group_token("1") != group_token(1)

    def test_scalar_is_encoded(self) -> None:
        assert group_token(35.0) == "35.0"
        assert group_token("Auto") == '"Auto"'


class TestBuildExtraGroups:
    def test_iso_aperture_and_shutter_groups(self) -> None:
        photos = (
            make_photo("a.jpg", iso=100, aperture_f=2.8, exposure_time_s=0.004),
            make_photo("b.jpg", iso=200, aperture_f=8.0, exposure_time_s=0.5),
            make_photo("c.jpg"),
        )
        groups = build_extra_groups(photos)

        assert set(groups) == {"iso", "aperture", "shutter"}

        iso = {group.key: group for group in groups["iso"]}
        assert [group.key for group in groups["iso"]] == [100, 200, None]
        assert iso[100].label == "100\u00a0ISO"
        assert iso[100].count == 1
        assert iso[100].share == pytest.approx(1 / 3)
        assert iso[None].label == UNSPECIFIED
        assert iso[None].count == 1

        aperture = {group.key: group for group in groups["aperture"]}
        assert [group.key for group in groups["aperture"]] == [2.8, 8.0, None]
        assert aperture[2.8].label == "f/2,8"
        assert aperture[8.0].label == "f/8"

        shutter = {group.key: group for group in groups["shutter"]}
        assert [group.key for group in groups["shutter"]] == [0.004, 0.5, None]
        assert shutter[0.004].label == "1/250\u00a0s"
        assert shutter[0.5].label == "0,5\u00a0s"

    def test_empty_photos_have_empty_groups(self) -> None:
        groups = build_extra_groups(())
        assert set(groups) == {"iso", "aperture", "shutter"}
        assert all(value == () for value in groups.values())

    def test_invalid_numeric_values_share_unspecified_group(self) -> None:
        photos = (
            make_photo("none.jpg"),
            make_photo(
                "zero.jpg", aperture_f=0.0, iso=0, exposure_time_s=0.0
            ),
            make_photo(
                "negative.jpg",
                aperture_f=-2.8,
                iso=-100,
                exposure_time_s=-0.004,
            ),
            make_photo(
                "nan.jpg",
                aperture_f=float("nan"),
                exposure_time_s=float("nan"),
            ),
            make_photo(
                "inf.jpg",
                aperture_f=float("inf"),
                exposure_time_s=float("inf"),
            ),
            make_photo("bool.jpg", iso=True),
        )

        groups = build_extra_groups(photos)
        for kind in ("iso", "aperture", "shutter"):
            assert [(group.key, group.count) for group in groups[kind]] == [
                (None, len(photos))
            ]


class TestBuildRows:
    def test_levels_rules_and_statuses(self) -> None:
        report = make_report(
            photos=(make_photo("a.jpg"), make_photo("b.jpg")),
            findings=(
                make_finding("iso_high", Severity.ATTENTION, ("a.jpg",)),
                make_finding("camera_summary", Severity.INFORMATION, ("a.jpg", "b.jpg")),
            ),
        )
        rows = build_rows(report, {"a.jpg": PhotoStatus.KEPT.value})
        by_path = {row.photo.relative_path: row for row in rows}

        assert [row.photo.relative_path for row in rows] == ["a.jpg", "b.jpg"]
        a_row = by_path["a.jpg"]
        assert a_row.level == "attention"
        assert a_row.rules == ("iso_high",)
        assert [finding.rule_id for finding in a_row.findings] == ["iso_high"]
        assert a_row.status_code == PhotoStatus.KEPT.value
        assert a_row.level_rank == 2

        b_row = by_path["b.jpg"]
        assert b_row.level == NONE_LEVEL
        assert b_row.rules == ()
        assert b_row.findings == ()
        assert b_row.status_code == PhotoStatus.TO_REVIEW.value
        assert b_row.level_rank == 4

    def test_profile_findings_do_not_color_the_table(self) -> None:
        report = make_report(
            photos=(make_photo("a.jpg"),),
            findings=(
                make_finding("duplicate_exact", Severity.AVERTISSEMENT, ("a.jpg",)),
                make_finding("camera_summary", Severity.PROBLEMATIQUE, ("a.jpg",)),
            ),
        )
        rows = build_rows(report, {})
        # duplicate_exact est un constat de lot (SUBSET), camera_summary un profil.
        assert rows[0].level == "avertissement"
        assert rows[0].rules == ("duplicate_exact",)

    def test_tokens_cover_every_kind(self) -> None:
        report = make_report(
            photos=(make_photo("a.jpg", width_effective=6000, height_effective=4000),)
        )
        row = build_rows(report, {})[0]
        assert set(row.tokens) == set(ALL_KINDS)
        assert row.tokens["dimensions"] == "[6000,4000]"
        assert row.tokens["gps"] == '"absent"'

    def test_white_balance_tokens_and_profile_group_ignore_case(self) -> None:
        report = make_report(
            photos=(
                make_photo("a.jpg", white_balance="auto"),
                make_photo("b.jpg", white_balance="AUTO"),
                make_photo("c.jpg", white_balance="Manual"),
            )
        )
        rows = {row.photo.relative_path: row for row in build_rows(report, {})}
        # Les deux variantes de casse portent le même jeton : un clic sur le
        # groupe « auto » filtre bien les deux photographies dans la table.
        assert rows["a.jpg"].tokens["white_balance"] == '"auto"'
        assert rows["b.jpg"].tokens["white_balance"] == '"auto"'
        assert rows["c.jpg"].tokens["white_balance"] == '"manual"'

        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        start = html.index('<section id="profil">')
        profile = html[start : html.index("</section>", start)]
        assert profile.count('data-kind="white_balance"') == 2
        assert 'data-kind="white_balance" data-key="&quot;auto&quot;"' in profile
        assert '<span class="lab">auto</span><span class="num">2 \u00b7 ' in profile
        assert '<span class="lab">Manual</span><span class="num">1 \u00b7 ' in profile

    @pytest.mark.parametrize("width", [None, 0])
    def test_missing_or_zero_dimensions_have_no_pixel_sort_value(
        self, width: int | None
    ) -> None:
        photo = make_photo(
            "partial.jpg",
            width_effective=width,
            height_effective=50,
            orientation=Orientation.LANDSCAPE,
        )
        row = build_rows(make_report(photos=(photo,)), {})[0]

        html = _row_html(row, include_gps=False)
        assert '<td data-v=""></td><td>Paysage</td>' in html
        assert "None×50" not in html

    def test_rules_are_ordered_by_catalog(self) -> None:
        report = make_report(
            photos=(make_photo("a.jpg"),),
            findings=(
                make_finding("iso_high", Severity.ATTENTION, ("a.jpg",)),
                make_finding("aperture_high", Severity.ATTENTION, ("a.jpg",)),
            ),
        )
        row = build_rows(report, {})[0]
        assert row.rules == ("aperture_high", "iso_high")

    def test_rows_are_sorted_by_level_then_path(self) -> None:
        report = make_report(
            photos=(make_photo("a.jpg"), make_photo("b.jpg")),
            findings=(
                make_finding("iso_high", Severity.ATTENTION, ("b.jpg",)),
                make_finding("unreadable_file", Severity.PROBLEMATIQUE, ("a.jpg",)),
            ),
        )
        rows = build_rows(report, {})
        assert [row.photo.relative_path for row in rows] == ["a.jpg", "b.jpg"]
        assert rows[0].level == "problematique"


class TestFlashColumn:
    _HEADER_RE = re.compile(
        r'<th scope="col" data-sort="[^"]*"><button type="button">([^<]+)</button></th>'
    )

    def test_flash_column_sits_between_speed_and_gps(self) -> None:
        report = make_report(photos=(make_photo("a.jpg", flash_fired=True),))
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        assert self._HEADER_RE.findall(html) == [
            "Fichier",
            "Niveau",
            "Signalements",
            "Statut",
            "Date et heure",
            "Format",
            "Dimensions",
            "Orientation",
            "Appareil",
            "Focale",
            "Ouv.",
            "ISO",
            "Vitesse",
            "Flash",
            "GPS",
            "Lecture",
        ]
        html_with_gps = render_html_report(
            report, {}, include_gps=True, max_rows=100, narratives=[]
        )
        headers_with_gps = self._HEADER_RE.findall(html_with_gps)
        assert headers_with_gps[-3:] == ["GPS", "Coordonnées", "Lecture"]

    def test_flash_cells_true_false_none(self) -> None:
        report = make_report(
            photos=(
                make_photo("fired.jpg", flash_fired=True),
                make_photo("not_fired.jpg", flash_fired=False),
                make_photo("unknown.jpg", flash_fired=None),
            )
        )
        rows = {row.photo.relative_path: row for row in build_rows(report, {})}
        cell_re = re.compile(r"<td\b[^>]*>.*?</td>", re.DOTALL)
        fired_cells = cell_re.findall(_row_html(rows["fired.jpg"], include_gps=False))
        not_fired_cells = cell_re.findall(
            _row_html(rows["not_fired.jpg"], include_gps=False)
        )
        unknown_cells = cell_re.findall(_row_html(rows["unknown.jpg"], include_gps=False))
        assert len(fired_cells) == 16
        assert fired_cells[13] == "<td>Oui</td>"
        assert not_fired_cells[13] == "<td>Non</td>"
        assert unknown_cells[13] == "<td></td>"

    def test_flash_finding_block_and_level_filter(self) -> None:
        report = make_report(
            photos=(make_photo("a.jpg", flash_fired=True),),
            findings=(
                make_finding(
                    "flash_fired",
                    Severity.INFORMATION,
                    ("a.jpg",),
                    message="Flash déclenché lors de la prise de vue.",
                    recommendation="L'usage du flash peut entraîner des variations d'éclairage.",
                ),
            ),
        )
        html = build_html_report(report, {"a.jpg": PhotoStatus.KEPT.value})
        assert 'data-rule-btn="flash_fired"' in html
        assert "Flash déclenché (1)" in html
        assert "Information (1)" in html


class TestRenderHtmlReport:
    def test_full_page_contains_dataset_and_narrative(self) -> None:
        report = make_report(
            photos=(make_photo("a.jpg"),),
            findings=(make_finding("iso_high", Severity.ATTENTION, ("a.jpg",)),),
            default_dataset_name="Mon dataset",
        )
        html = render_html_report(
            report,
            {"a.jpg": PhotoStatus.KEPT.value},
            include_gps=False,
            max_rows=100,
            narratives=["Paragraphe narratif."],
        )
        assert html.startswith("<!DOCTYPE html>")
        assert "<title>Rapport — Mon dataset</title>" in html
        assert "Paragraphe narratif." in html
        assert "Les coordonnées GPS sont exclues" in html
        assert "Conservée" in html
        assert 'href="#photos"' in html
        assert 'id="photos"' in html

    def test_gps_note_can_be_included(self) -> None:
        report = make_report(photos=(make_photo("a.jpg"),))
        html = render_html_report(
            report, {}, include_gps=True, max_rows=100, narratives=[]
        )
        assert "Les coordonnées GPS sont incluses" in html

    def test_partial_report_shows_banner(self) -> None:
        report = make_report(photos=(make_photo("a.jpg"),), is_partial=True)
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        assert "Analyse partielle" in html
        assert "analyse partielle (annulée)" in html

    def test_truncated_table_shows_banner(self) -> None:
        report = make_report(
            photos=(make_photo("a.jpg"), make_photo("b.jpg"))
        )
        html = render_html_report(
            report, {}, include_gps=False, max_rows=1, narratives=[]
        )
        assert "1 lignes sur 2" in html
        assert "Photographies (1 sur 2)" in html

    def test_export_note_is_conditioned_by_preparation(self) -> None:
        report = make_report(photos=(make_photo("a.jpg"),))
        note = (
            "Ce rapport enregistre l’état du tri (conservées / rejetées) au moment "
            "de l’export, sans déplacer les photographies. Il est recommandé de le "
            "réexporter après l’étape « 3. Appliquer les rejets et renommer »."
        )
        without_preparation = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        assert f'<p class="report-note">{note}</p>' in without_preparation
        assert without_preparation.index('id="photos"') < without_preparation.index(
            'class="report-note"'
        )
        assert without_preparation.index('class="report-note"') < (
            without_preparation.index("Rapport autonome généré")
        )

        with_preparation = render_html_report(
            report,
            {},
            include_gps=False,
            max_rows=100,
            narratives=[],
            preparation_applied=True,
        )
        assert '<p class="report-note">' not in with_preparation
        assert note not in with_preparation

    def test_status_filter_and_column_group_domain_statuses(self) -> None:
        report = make_report(
            photos=(
                make_photo("a.jpg"),
                make_photo("b.jpg"),
                make_photo("c.jpg"),
                make_photo("d.jpg"),
            )
        )
        html = render_html_report(
            report,
            {
                "a.jpg": PhotoStatus.TO_REVIEW.value,
                "b.jpg": PhotoStatus.KEPT.value,
                "c.jpg": PhotoStatus.REJECTED.value,
                "d.jpg": PhotoStatus.UNUSABLE.value,
            },
            include_gps=False,
            max_rows=100,
            narratives=[],
        )
        assert '<option value="conserved">Conservées (2)</option>' in html
        assert '<option value="rejected">Rejetées (1)</option>' in html
        assert '<option value="unusable">Non exploitables (1)</option>' in html
        assert '<option value="to_review">' not in html
        assert '<option value="kept">' not in html
        assert html.count("<td>Conservées</td>") == 2
        assert html.count("<td>Rejetées</td>") == 1
        assert html.count("<td>Non exploitables</td>") == 1
        assert 'data-status="conserved"' in html
        assert 'data-status="rejected"' in html
        assert 'data-status="unusable"' in html
        assert "À examiner" not in html
        assert "<td>Conservée</td>" not in html

    def test_file_names_are_escaped(self) -> None:
        report = make_report(photos=(make_photo("<script>.jpg"),))
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        assert "<script>.jpg" not in html
        assert "&lt;script&gt;.jpg" in html

    def test_timeline_section_is_rendered_when_dates_exist(self) -> None:
        report = make_report(
            photos=(
                make_photo("a.jpg", datetime_original=datetime(2024, 1, 1, 10, 0)),
                make_photo("b.jpg", datetime_original=datetime(2024, 1, 1, 10, 5)),
            )
        )
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        assert 'id="chronologie"' in html
        assert 'href="#chronologie"' in html

    def test_timeline_histogram_legend_matches_grouped_rendering(self) -> None:
        photos = make_dated_photos(
            TIMELINE_TICK_LIMIT + 1,
            start=datetime(2024, 1, 1, 10, 0),
            step_seconds=1.0,
        )
        report = make_report(photos=photos)
        html = _section_timeline(report, {})

        assert 'id="chronologie"' in html
        assert "<rect" in html
        assert "<title>" not in html
        assert "Une barre par photographie" not in html
        assert "Survolez-les" not in html
        assert "histogramme" in html.lower()


class TestNarrativeFormatting:
    def test_bullets_are_stripped_and_paragraphs_separated(self) -> None:
        html = _render_narratives(["▶ Premier point.", "Deuxième point.", ""])
        assert html == "<p>▶ Premier point.</p><p>▶ Deuxième point.</p>"

    def test_text_is_escaped(self) -> None:
        assert _render_narratives(["<script>"]) == "<p>▶ &lt;script&gt;</p>"

    def test_narrative_newlines_render_as_br(self) -> None:
        assert _render_narratives(["Ligne 1.\nLigne 2."]) == (
            "<p>▶ Ligne 1.<br>Ligne 2.</p>"
        )

    def test_undated_temporal_placeholder_is_rendered(self) -> None:
        assert _render_narratives(
            ["Plage temporelle\n    Aucune information temporelle disponible."]
        ) == (
            "<p>▶ <strong>Plage temporelle</strong><br>"
            "&nbsp;&nbsp;&nbsp;&nbsp;Aucune information temporelle disponible.</p>"
        )

    def test_session_labels_are_bold(self) -> None:
        html = _render_narratives(
            [
                (
                    "Plage temporelle\n"
                    "    Session 1 · 1 photographie : 01/02/2011 09:44.\n"
                    "    Session 2 · 44 photographies : 01/01/2014 11:29 → 11:33 (4 min)."
                    "\n7 autres sessions non détaillées. 73 photographies sans date."
                )
            ]
        )
        assert html == (
            "<p>▶ <strong>Plage temporelle</strong><br>&nbsp;&nbsp;&nbsp;&nbsp;"
            "<strong>Session 1</strong> · 1 photographie : 01/02/2011 09:44."
            "<br>&nbsp;&nbsp;&nbsp;&nbsp;"
            "<strong>Session 2</strong> · 44 photographies : "
            "01/01/2014 11:29 → 11:33 (4 min)."
            "<br>7 autres sessions non détaillées. 73 photographies sans date.</p>"
        )

    def test_shared_aperture_is_reformulated(self) -> None:
        html = _render_narratives(
            ["Les ouvertures s'échelonnent de f/2,8 à f/2,8."]
        )
        assert (
            html
            == "<p>▶ Une seule ouverture f/2,8 est partagée par toutes les "
            "photographies.</p>"
        )

    def test_shared_iso_is_reformulated(self) -> None:
        html = _render_narratives(
            ["Les sensibilités s'échelonnent de 100 ISO à 100 ISO."]
        )
        assert "Une seule sensibilité 100 ISO est partagée" in html

    def test_shared_shutter_speed_is_reformulated(self) -> None:
        html = _render_narratives(
            ["Les vitesses d'obturation s'échelonnent de 1/250 s à 1/250 s."]
        )
        assert "Une seule vitesse d&#x27;obturation 1/250 s est partagée" in html

    def test_single_exposure_clause_with_coverage_is_split(self) -> None:
        html = _render_narratives(
            [
                (
                    "Un seul modèle de caméra renseigné (1 photographie renseignée sur 2) : le X ; "
                    "l'ouverture est de f/8 (1 photographie renseignée sur 2)."
                )
            ]
        )
        assert html.count("<p>") == 2
        assert (
            "L&#x27;ouverture est de f/8 "
            '<span class="muted">- (1 photographie renseignée sur 2).</span>'
        ) in html

    def test_equipment_and_exposure_are_split(self) -> None:
        html = _render_narratives(
            [
                (
                    "2 modèles de caméras ont été utilisés : Canon, Nikon ; "
                    "les ouvertures s'échelonnent de f/2,8 à f/8."
                )
            ]
        )
        assert "2 modèles de caméras ont été utilisés :<br>Canon, Nikon ;</p>" in html
        assert "<p>▶ Les ouvertures s&#x27;échelonnent de f/2,8 à f/8.</p>" in html

    def test_exposure_clauses_are_broken_and_indented(self) -> None:
        html = _render_narratives(
            [
                (
                    "Les ouvertures s'échelonnent de f/1,8 à f/9 "
                    "(87 photographies renseignées sur 155) ; "
                    "les sensibilités s'échelonnent de 20 à 6400 ISO "
                    "(86 photographies renseignées sur 155) ; "
                    "les vitesses d'obturation s'échelonnent de 1/3096 s à 1/3 s "
                    "(87 photographies renseignées sur 155)."
                )
            ]
        )
        assert html == (
            "<p>▶ Les ouvertures s&#x27;échelonnent de f/1,8 à f/9 "
            '<span class="muted">- (87 photographies renseignées sur 155) ;</span>'
            "<br>&nbsp;&nbsp;&nbsp;&nbsp;Les sensibilités s&#x27;échelonnent de 20 "
            'à 6400 ISO <span class="muted">- (86 photographies renseignées sur 155) ;</span>'
            "<br>&nbsp;&nbsp;&nbsp;&nbsp;Les vitesses d&#x27;obturation "
            "s&#x27;échelonnent de 1/3096 s à 1/3 s "
            '<span class="muted">- (87 photographies renseignées sur 155).</span></p>'
        )

    def test_equipment_helper_escapes_and_breaks_camera_list(self) -> None:
        html = _format_equipment_html(
            "2 modèles de caméras ont été utilisés : Canon <R5>, Nikon", ";"
        )
        assert html == (
            "2 modèles de caméras ont été utilisés :<br>Canon &lt;R5&gt;, Nikon ;"
        )

    def test_equipment_helper_breaks_partial_coverage_camera_list(self) -> None:
        html = _format_equipment_html(
            "9 modèles de caméra renseignés (86 photographies renseignées sur 155) : "
            "FUJIFILM X-M1, Canon EOS 5D Mark III, avec 8 objectifs renseignés "
            "(38 photographies renseignées sur 155) ; focales de 4 mm à 200 mm.",
            ";",
        )
        assert html == (
            "9 modèles de caméra renseignés (86 photographies renseignées sur 155) :"
            "<br>FUJIFILM X-M1, Canon EOS 5D Mark III, avec 8 objectifs renseignés "
            "(38 photographies renseignées sur 155) ; focales de 4 mm à 200 mm ;"
        )

    def test_narratives_appear_in_full_report(self) -> None:
        report = make_report(photos=(make_photo("a.jpg"),))
        html = render_html_report(
            report,
            {},
            include_gps=False,
            max_rows=100,
            narratives=["Les ouvertures s'échelonnent de f/2,8 à f/2,8."],
        )
        assert "Une seule ouverture f/2,8 est partagée" in html
        assert "<p>▶" in html


class TestSummaryCards:
    def test_dashboard_contains_cards_then_summary_content(self) -> None:
        report = _rich_summary_report()
        html = render_html_report(
            report,
            {},
            include_gps=False,
            max_rows=100,
            narratives=["Paragraphe narratif."],
            equipment_facts=equipment_facts(report),
        )
        dashboard_start = html.index(
            '<section id="tableau-de-bord"><h2>Tableau de bord</h2>'
        )
        dashboard_end = html.index("</section>", dashboard_start)
        dashboard_section = html[dashboard_start:dashboard_end]
        cards = html.index('<div class="cards summary-cards">')
        summary = html.index('<div class="narrative">')
        assert dashboard_start < cards < summary < dashboard_end
        assert dashboard_section.count('<div class="card stat" data-card="') == 9
        assert (
            '<div class="narrative"><p>▶ Paragraphe narratif.</p>'
            in dashboard_section
        )
        assert (
            '<h3 class="equip-group">Information d\u2019exposition</h3>'
            in dashboard_section
        )
        assert "<strong>Équipement et exposition</strong>" not in dashboard_section
        assert '<p class="equip-title">' not in dashboard_section
        assert '<h3 class="equip-group">Équipement</h3>' not in dashboard_section
        assert "<h3>Photographies par niveau</h3>" not in dashboard_section
        assert '<section id="synthese">' not in html
        assert '<h2>Synthèse d\u2019exécution</h2>' not in html
        assert "Synthèse" not in html.split("</nav>", 1)[0]
        assert (
            '<a href="#tableau-de-bord">Tableau de bord</a>'
            '<a href="#signalements-photographies">Signalements des photographies</a>'
            in html
        )
        assert 'href="#synthese"' not in html

    def test_cards_keep_dashboard_titles_and_order(self) -> None:
        report = _rich_summary_report()
        html = render_html_report(
            report,
            {},
            include_gps=False,
            max_rows=100,
            narratives=[],
            equipment_facts=equipment_facts(report),
        )
        cards = re.findall(
            r'<div class="card stat" data-card="([^"]+)"[^>]*><h3>([^<]+)</h3>',
            html,
        )
        assert cards == [
            ("total_files", "Fichiers détectés"),
            ("images_supported", "Photographies analysées"),
            ("volume", "Volume des photographies analysées"),
            ("date_range", "Plage temporelle"),
            ("gps", "Couverture GPS"),
            ("formats", "Formats rencontrés"),
            ("cameras", "Appareils | objectifs | focales"),
            ("metadata", "Métadonnées présentes"),
            ("findings", "Signalements"),
        ]
        assert '<div class="tiles">' not in html
        assert '<div class="tile"' not in html

    def test_photo_findings_section_is_renamed(self) -> None:
        report = _rich_summary_report()
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        assert (
            '<section id="signalements-photographies">'
            "<h2>Signalements des photographies</h2>" in html
        )
        assert (
            '<a href="#signalements-photographies">'
            "Signalements des photographies</a>" in html
        )
        assert '<h2>À examiner</h2>' not in html
        assert 'href="#examiner"' not in html
        findings = _summary_cards_by_key(html)["findings"]
        assert (
            '<a href="#signalements-photographies">'
            "Signalements des photographies</a>" in findings
        )

    def test_level_distribution_is_linear_before_frequent_findings(self) -> None:
        report = _rich_summary_report()
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        findings_start = html.index('<section id="signalements-photographies">')
        findings_end = html.index("</section>", findings_start)
        section = html[findings_start:findings_end]
        assert "Photographies par niveau\u00a0: " in section
        assert "Problématique : 1\u00a0photo (33,3\u00a0%)" in section
        assert "Avertissement : 2\u00a0photos (66,7\u00a0%)" in section
        assert section.index("Photographies par niveau") < section.index(
            "Signalements les plus fréquents"
        )
        assert "data-level-btn" not in html
        assert '<div class="levelbar" aria-hidden="true">' not in html

    def test_level_distribution_sentence_without_findings(self) -> None:
        report = make_report(photos=(make_photo("a.jpg"),))
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        findings_start = html.index('<section id="signalements-photographies">')
        findings_end = html.index("</section>", findings_start)
        section = html[findings_start:findings_end]
        assert "Aucun signalement de photo ou de lot." in section
        assert (
            "Photographies par niveau\u00a0: Sans signalement : "
            "1\u00a0photo (100\u00a0%)."
        ) in section

    def test_frequent_findings_paragraph_is_at_end_of_photo_findings(
        self,
    ) -> None:
        report = _rich_summary_report()
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        dashboard_start = html.index('<section id="tableau-de-bord">')
        dashboard_end = html.index("</section>", dashboard_start)
        assert (
            "Signalements les plus fréquents"
            not in html[dashboard_start:dashboard_end]
        )
        findings_start = html.index('<section id="signalements-photographies">')
        findings_end = html.index("</section>", findings_start)
        findings_section = html[findings_start:findings_end]
        assert "Signalements les plus fréquents" in findings_section
        assert findings_section.index(
            "Signalements les plus fréquents"
        ) > findings_section.rindex("</details>")

    def test_rich_cards_align_with_dashboard_metrics_and_enrich(self) -> None:
        report = _rich_summary_report()
        html = render_html_report(
            report,
            {},
            include_gps=False,
            max_rows=100,
            narratives=[],
            equipment_facts=equipment_facts(report),
        )
        cards = _summary_cards_by_key(html)

        files = cards["total_files"]
        assert "5" in files
        assert "(dont 2 non images ignorés)" in files
        assert '<span class="stat-k">Fichiers ignorés (2)</span>' in files
        assert "Non analysés" in files
        assert "<code>notes.txt</code>" in files
        assert "<code>thumbs.db</code>" in files
        assert 'href="#fichiers-ignores"' not in files
        assert 'id="fichiers-ignores"' not in html

        photos = cards["images_supported"]
        assert "(dont 1 illisible)" in photos
        assert "2 exploitables (lecture OK)" in photos
        assert "Fichiers ignorés" not in photos

        assert html.count('<span class="stat-k">Fichiers ignorés (2)</span>') == 1

        volume = cards["volume"]
        assert "3,0\u00a0Mo" in volume
        assert "1,0\u00a0Mo" in volume

        dates = cards["date_range"]
        assert "01/01/2026 10:00 → 10:05 (5 min)" in dates
        assert "2\u00a0photographies datées · 1 sans date" not in dates
        assert 'href="#chronologie"' in dates

        gps = cards["gps"]
        assert "1 " in gps and "(+ 1 invalide)" in gps and "/ 3 (33\u00a0%)" in gps
        assert 'data-kind="gps"' in gps
        assert "Géolocalisées (exploitables)" in gps
        assert "GPS incomplet" in gps
        assert "Sans GPS" in gps

        formats = cards["formats"]
        assert 'data-kind="format"' in formats
        assert "JPEG" in formats and "PNG" in formats
        assert "Non renseigné" in formats

        cameras = cards["cameras"]
        assert "2 appareils, 2 objectifs, " in cameras
        assert "2 focales (mixtes)" in cameras
        assert 'data-kind="camera"' in cameras
        assert 'data-kind="lens"' in cameras
        assert 'data-kind="focal"' in cameras
        assert "Canon EOS R5" in cameras

        metadata = cards["metadata"]
        assert "2 / 3 photographies (67 %)" in metadata
        assert "Appareil : 2 / 3" in metadata
        assert "Focale : 2 / 3" in metadata
        assert "Date de prise de vue : 2 / 3" in metadata
        assert "Équipement et exposition (hors date) : 2 / 3" in metadata

        findings = cards["findings"]
        assert "Problématique : 1," in findings
        assert "Avertissement : 1," in findings
        assert "Attention : 1" in findings
        assert "Information : 1 constat (hors compteurs ci-dessus)" in findings
        assert "Doublons exacts : 1\u00a0groupe — 2\u00a0fichiers concernés" in findings

    def test_temporal_narrative_moves_to_date_card_details(self) -> None:
        report = _rich_summary_report()
        narrative = (
            "Plage temporelle\n"
            "    Session 1 · 2 photographies : 01/01/2026 10:00 → 10:05 (5 min).\n"
            "7 autres sessions non détaillées. 73 photographies sans date. "
            "1 photo est rejetée."
        )
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[narrative]
        )
        date_card = _summary_cards_by_key(html)["date_range"]
        details_index = date_card.index('<details class="stat-details">')
        main_part, details_part = date_card[:details_index], date_card[details_index:]
        assert "Session 1" not in main_part
        assert "1 photographie sans date" not in main_part
        assert '<div class="stat-narrative"><p>' in details_part
        assert "Plage temporelle" not in details_part
        assert "▶" not in details_part
        assert (
            "<strong>Session 1</strong> · 2 photographies : "
            "01/01/2026 10:00 → 10:05 (5 min)."
            in details_part
        )
        assert (
            "7 autres sessions non détaillées.<br>"
            "2 photographies avec date. 73 sans date."
            in details_part
        )
        assert "73 photographies sans date" not in details_part
        assert "1 photo est rejetée" not in details_part
        assert '<section id="synthese">' not in html
        assert html.count("Session 1") == 1

    def test_build_html_report_moves_generated_temporal_narrative(self) -> None:
        report = make_report(
            photos=(
                make_photo(
                    "a.jpg", datetime_original=datetime(2026, 1, 1, 10, 0)
                ),
            )
        )
        html = build_html_report(report, {})
        date_card = _summary_cards_by_key(html)["date_range"]
        details_index = date_card.index('<details class="stat-details">')
        details_part = date_card[details_index:]
        assert "1 photographie : 01/01/2026 10:00." in details_part
        assert "Plage temporelle" not in details_part
        assert "▶" not in details_part
        assert '<section id="synthese">' not in html
        assert html.count("1 photographie : 01/01/2026 10:00.") == 1

    def test_temporal_undated_phrase_uses_singular_dated_count(self) -> None:
        report = make_report(
            photos=(
                make_photo("a.jpg", datetime_original=datetime(2026, 1, 1, 10, 0)),
                make_photo("b.jpg", datetime_original=None),
            )
        )
        html = render_html_report(
            report,
            {},
            include_gps=False,
            max_rows=100,
            narratives=[
                "Plage temporelle\n"
                "    1 photographie : 01/01/2026 10:00.\n"
                "1 photographie sans date."
            ],
        )
        date_card = _summary_cards_by_key(html)["date_range"]
        details_part = date_card[date_card.index('<details class="stat-details">'):]
        assert "1 photographie avec date. 1 sans date." in details_part

    def test_build_html_report_shows_dated_count_before_undated(self) -> None:
        report = _rich_summary_report()
        html = build_html_report(report, {})
        date_card = _summary_cards_by_key(html)["date_range"]
        details_part = date_card[date_card.index('<details class="stat-details">'):]
        assert "2 photographies avec date. 1 sans date." in details_part

    def test_build_html_report_omits_rejected_count_from_date_details(self) -> None:
        report = make_report(
            photos=(
                make_photo(
                    "a.jpg", datetime_original=datetime(2026, 1, 1, 10, 0)
                ),
            )
        )
        html = build_html_report(report, {"a.jpg": PhotoStatus.REJECTED.value})
        date_card = _summary_cards_by_key(html)["date_range"]
        details_part = date_card[date_card.index('<details class="stat-details">'):]
        assert "1 photo est rejetée" not in details_part
        assert "1 photo est rejetée" not in html

    def test_summary_cards_force_three_columns(self) -> None:
        html = render_html_report(
            make_report(), {}, include_gps=False, max_rows=100, narratives=[]
        )
        assert (
            ".cards.summary-cards{grid-template-columns:repeat(3,minmax(0,1fr))"
            in html
        )

    def test_card_details_are_collapsed_by_default(self) -> None:
        report = _rich_summary_report()
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        cards = _summary_cards_by_key(html)
        assert len(cards) == 9
        for card in cards.values():
            assert '<details class="stat-details"><summary>Détails</summary>' in card
            assert '<details class="stat-details" open' not in card
            assert '<ul class="stat-list">' in card

    def test_empty_report_cards_keep_default_states(self) -> None:
        html = render_html_report(
            make_report(), {}, include_gps=False, max_rows=100, narratives=[]
        )
        cards = _summary_cards_by_key(html)
        assert cards["gps"].count('<span class="stat-muted">Aucune</span>') == 1
        assert "—" in cards["formats"]
        assert "0 appareil, 0 objectif" in cards["cameras"]
        assert "focale non renseignée" in cards["cameras"]
        assert "0 / 0 photographies (0 %)" in cards["metadata"]
        assert "sev problematique zero" in cards["findings"]
        assert "Information :" not in cards["findings"]

    def test_zero_finding_count_style_wins_over_severity_color(self) -> None:
        html = render_html_report(
            make_report(), {}, include_gps=False, max_rows=100, narratives=[]
        )
        style = html[html.index("<style>") : html.index("</style>")]
        zero_rule = style.index(".sev.zero{")
        for level in ("information", "attention", "avertissement", "problematique"):
            assert zero_rule > style.index(f".sev.{level}{{")

    def test_cards_escape_file_metadata_values(self) -> None:
        report = make_report(
            photos=(
                make_photo(
                    "a.jpg",
                    format="<b>RAW</b>",
                    camera_make="<script>alert(1)</script>",
                    camera_model="EOS",
                    lens_model="Lens & Co",
                    focal_length_mm=35.0,
                ),
            ),
            summary=make_summary(
                total_files_detected=2,
                images_supported=1,
                non_image_files_ignored=1,
                total_volume_bytes=10,
            ),
            ignored_files=("<script>ignored</script>",),
        )
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        cards = _summary_cards_by_key(html)
        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in cards["cameras"]
        assert "<script>ignored</script>" not in html
        assert "&lt;script&gt;ignored&lt;/script&gt;" in cards["total_files"]
        assert "<b>RAW</b>" not in html
        assert "&lt;b&gt;RAW&lt;/b&gt;" in cards["formats"]
        assert "Lens &amp; Co" in cards["cameras"]

    def test_ignored_files_list_is_capped_in_total_files_card(self) -> None:
        ignored = tuple(f"ignore_{index:02d}.txt" for index in range(27))
        report = make_report(
            photos=(make_photo("a.jpg"),),
            summary=make_summary(
                total_files_detected=28,
                images_supported=1,
                non_image_files_ignored=27,
                total_volume_bytes=10,
            ),
            ignored_files=ignored,
        )
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        files = _summary_cards_by_key(html)["total_files"]
        assert "Fichiers ignorés (27)" in files
        assert "ignore_00.txt" in files
        assert "ignore_24.txt" in files
        assert "ignore_25.txt" not in files
        assert "… et 2\u00a0autres fichiers ignorés" in files

    def test_images_supported_without_unreadable_has_no_unreadable_block(
        self,
    ) -> None:
        report = make_report(photos=(make_photo("a.jpg"),))
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        photos = _summary_cards_by_key(html)["images_supported"]
        assert "Fichiers illisibles" not in photos
        assert "data-rule-btn" not in photos
        assert "stat-unreadable" not in photos
        assert "1 exploitable (lecture OK)" in photos

    def test_images_supported_lists_unreadable_files_in_details(self) -> None:
        report = make_report(
            photos=(
                make_photo("a.jpg"),
                make_photo(
                    "c_corrupt.jpg",
                    read_result=ReadResult.UNREADABLE,
                    read_error="cannot identify image file",
                ),
            ),
        )
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        photos = _summary_cards_by_key(html)["images_supported"]
        main_part, details_part = photos.split(
            '<details class="stat-details">', 1
        )
        assert "<details class=\"stat-details\" open" not in photos
        assert "(dont 1 illisible)" in main_part
        assert "Fichiers illisibles" not in main_part
        assert "data-rule-btn" not in main_part
        assert "1 exploitable (lecture OK)" in details_part
        assert (
            '<span class="stat-k">Fichiers illisibles (1)</span>' in details_part
        )
        assert (
            '<span class="stat-muted stat-note">Verrouillés « Non exploitables », '
            "déplacés vers _Rejected/Unreadable/ à la préparation</span>"
            in details_part
        )
        assert (
            '<button type="button" class="linkbtn js-only stat-unreadable-btn" '
            'data-rule-btn="unreadable_file" aria-pressed="false">'
            "Voir dans la table</button>" in details_part
        )
        assert (
            '<div class="stat-unreadable"><code>c_corrupt.jpg</code></div>'
            in details_part
        )
        assert details_part.count("<details") == 0
        assert 'doc.querySelectorAll("[data-rule-btn]")' in html

    def test_unreadable_list_at_threshold_has_no_scroll_area(self) -> None:
        photos = tuple(
            make_photo(f"bad_{index:02d}.jpg", read_result=ReadResult.UNREADABLE)
            for index in range(UNREADABLE_SCROLL_THRESHOLD)
        )
        report = make_report(photos=photos)
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        card = _summary_cards_by_key(html)["images_supported"]
        assert (
            f"Fichiers illisibles ({UNREADABLE_SCROLL_THRESHOLD})" in card
        )
        assert "stat-unreadable-scroll" not in card
        assert '<div class="stat-unreadable">' in card
        assert (
            ".stat-unreadable-scroll{max-height:220px;overflow-y:auto" in html
        )
        positions = [
            card.index(f"<code>bad_{index:02d}.jpg</code>")
            for index in range(UNREADABLE_SCROLL_THRESHOLD)
        ]
        assert positions == sorted(positions)
        for index in range(UNREADABLE_SCROLL_THRESHOLD):
            assert f"<code>bad_{index:02d}.jpg</code>" in card

    def test_unreadable_list_above_threshold_keeps_all_names_in_scroll(
        self,
    ) -> None:
        count = UNREADABLE_SCROLL_THRESHOLD + 3
        photos = tuple(
            make_photo(f"bad_{index:02d}.jpg", read_result=ReadResult.UNREADABLE)
            for index in reversed(range(count))
        )
        report = make_report(photos=photos)
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        card = _summary_cards_by_key(html)["images_supported"]
        assert f"Fichiers illisibles ({count})" in card
        assert '<div class="stat-unreadable stat-unreadable-scroll">' in card
        assert "… et" not in card
        assert (
            ".stat-unreadable-scroll{max-height:none;overflow:visible}" in html
        )
        positions = [
            card.index(f"<code>bad_{index:02d}.jpg</code>")
            for index in range(count)
        ]
        assert positions == sorted(positions)
        for index in range(count):
            assert f"<code>bad_{index:02d}.jpg</code>" in card
        details_part = card.split('<details class="stat-details">', 1)[1]
        assert details_part.count("<details") == 0

    def test_unreadable_names_are_escaped(self) -> None:
        hostile = 'bad"<img src=x onerror=1>.jpg'
        report = make_report(
            photos=(
                make_photo(hostile, read_result=ReadResult.UNREADABLE),
            ),
        )
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        card = _summary_cards_by_key(html)["images_supported"]
        assert "<img src=x onerror=1>" not in card
        assert "&lt;img src=x onerror=1&gt;" in card
        assert "bad&quot;&lt;img src=x onerror=1&gt;.jpg" in card

    def test_cards_never_expose_gps_coordinates(self) -> None:
        report = _rich_summary_report()
        html = render_html_report(
            report, {}, include_gps=False, max_rows=100, narratives=[]
        )
        cards = _summary_cards_by_key(html)
        for card in cards.values():
            assert "48.0" not in card
            assert "2.0" not in card

    def test_stat_card_escapes_title_key_and_hint(self) -> None:
        html = _stat_card(
            'k"ey', "<T>", "<main>", ["<detail>"], hint='h"int'
        )
        assert html == (
            '<div class="card stat" data-card="k&quot;ey" title="h&quot;int">'
            "<h3>&lt;T&gt;</h3>"
            '<div class="stat-main"><main></div>'
            '<details class="stat-details"><summary>Détails</summary>'
            '<ul class="stat-list"><li><detail></li></ul></details></div>'
        )
