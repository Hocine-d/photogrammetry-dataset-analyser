"""Tests du panneau de détail (gui.photo_detail)."""

from __future__ import annotations

from datetime import datetime

from core.models import GpsState, Orientation, PhotoStatus, ReadResult, Scope, Severity
from gui.photo_detail import (
    EMPTY_MESSAGE,
    MINORITY_SHARE_THRESHOLD,
    MUTED_COLOR,
    SEVERITY_COLORS,
    build_detail_html,
)
from rules.profile import build_groups
from tests.factories import make_finding, make_gps, make_photo


def group_index(photos, focal_rounding_mm: float = 0.1):
    return {
        kind: {group.key: group for group in groups}
        for kind, groups in build_groups(photos, focal_rounding_mm).items()
    }


class TestBuildDetailHtml:
    def test_constants_and_empty_selection_message(self) -> None:
        assert EMPTY_MESSAGE.startswith("Sélectionnez une photographie")
        assert MINORITY_SHARE_THRESHOLD == 0.15
        assert MUTED_COLOR == "#9aa3b2"

    def test_path_is_escaped_and_no_findings(self) -> None:
        html = build_detail_html("dossier<&>.jpg", None, ())
        assert "dossier&lt;&amp;&gt;.jpg" in html
        assert "Aucun signalement." in html
        assert "Particularités vs lot" not in html
        assert 'href="profile"' not in html

    def test_status_badge_groups_and_ignores_unknown(self) -> None:
        kept_badge = (
            ' <span style="color:#22c55e;">\u2714\ufe0f</span> '
            '<b><span style="color:#22c55e;">Conservée</span></b>'
        )
        for code in (PhotoStatus.TO_REVIEW, PhotoStatus.KEPT.value):
            header = build_detail_html(
                "a.jpg", None, (), status_code=code
            ).split("<br>")[0]
            assert "Conservée" in header
            assert kept_badge in header
            assert "\u2014" not in header
        rejected = build_detail_html("a.jpg", None, (), status_code="rejected")
        assert "Rejetée" in rejected
        assert "#ef4444" in rejected
        assert (
            ' <span style="color:#ef4444;">\u274c</span> '
            '<b><span style="color:#ef4444;">Rejetée</span></b>'
        ) in rejected.split("<br>")[0]
        assert "\u2014" not in rejected.split("<br>")[0]
        unusable = build_detail_html(
            "a.jpg", None, (), status_code=PhotoStatus.UNUSABLE
        )
        assert "Non exploitable" in unusable
        assert "#6b7280" in unusable
        assert " \u2014 <b>" in unusable.split("<br>")[0]
        assert "inconnu" not in build_detail_html(
            "a.jpg", None, (), status_code="inconnu"
        )
        assert "\u2014" not in build_detail_html(
            "a.jpg", None, (), status_code=None
        ).split("<br>")[0]

    def test_selected_count_and_non_nominal_read_result(self) -> None:
        photo = make_photo(
            "a.jpg",
            format="JPEG",
            size_bytes=2048,
            read_result=ReadResult.METADATA_ONLY,
            read_error="erreur <lecture>",
        )
        html = build_detail_html("a.jpg", photo, (), selected_count=3)
        assert "<i>3 photographies sélectionnées \u2014 photo active</i>" in html
        assert "JPEG \u00b7 100\u00d750 \u00b7 Paysage \u00b7 2,0\u00a0Ko" in html
        assert "Métadonnées seules" in html
        assert "metadata_only" not in html
        assert "erreur &lt;lecture&gt;" in html

    def test_ok_read_result_is_omitted_unless_read_error_present(self) -> None:
        clean = make_photo("a.jpg", format="JPEG", read_result=ReadResult.OK)
        html_clean = build_detail_html("a.jpg", clean, ())
        assert "Lecture" not in html_clean
        assert "photographies sélectionnées" not in html_clean

        with_err = make_photo(
            "a.jpg", format="JPEG", read_result=ReadResult.OK, read_error="avertissement"
        )
        html_err = build_detail_html("a.jpg", with_err, ())
        assert "Lecture OK" in html_err
        assert "avertissement" in html_err

    def test_unreadable_and_unsupported_labels(self) -> None:
        unreadable = make_photo(
            "bad.jpg",
            format=None,
            width_raw=None,
            height_raw=None,
            read_result=ReadResult.UNREADABLE,
            read_error="corrompu",
            datetime_original=None,
        )
        html_unr = build_detail_html(
            "bad.jpg", unreadable, (), status_code=PhotoStatus.UNUSABLE
        )
        assert "Illisible" in html_unr
        assert "#ef4444" in html_unr
        assert "corrompu" in html_unr
        assert "Sans date" not in html_unr
        assert "Sans GPS" not in html_unr

        unsupported = make_photo("x.raw", read_result=ReadResult.UNSUPPORTED)
        assert "Format non supporté" in build_detail_html("x.raw", unsupported, ())

    def test_compact_exposure_line_without_35mm_and_highlights(self) -> None:
        photo = make_photo(
            "a.jpg",
            focal_length_mm=24.0,
            focal_length_35mm=36.0,
            aperture_f=16.0,
            exposure_time_s=1 / 10,
            iso=3200,
        )
        findings = (
            make_finding("aperture_high", Severity.ATTENTION, ("a.jpg",), message="f/16"),
            make_finding("aperture_high", Severity.PROBLEMATIQUE, ("a.jpg",), message="critique"),
            make_finding("slow_shutter", Severity.AVERTISSEMENT, ("a.jpg",), message="lente"),
            make_finding("iso_high", Severity.AVERTISSEMENT, ("a.jpg",), message="ISO haut"),
        )
        html = build_detail_html("a.jpg", photo, findings)
        assert "24\u00a0mm" in html
        assert "36\u00a0mm" not in html
        assert f'<b><span style="color:{SEVERITY_COLORS["problematique"]};">f/16</span></b>' in html
        assert f'<b><span style="color:{SEVERITY_COLORS["avertissement"]};">1/10\u00a0s</span></b>' in html
        assert f'<b><span style="color:{SEVERITY_COLORS["avertissement"]};">ISO\u00a03200</span></b>' in html

    def test_flash_state_in_exposure_line_and_highlight(self) -> None:
        fired = make_photo("a.jpg", flash_fired=True)
        findings = (
            make_finding(
                "flash_fired",
                Severity.INFORMATION,
                ("a.jpg",),
                message="Flash déclenché lors de la prise de vue.",
            ),
        )
        html = build_detail_html("a.jpg", fired, findings)
        assert (
            f'<b><span style="color:{SEVERITY_COLORS["information"]};">'
            "Flash déclenché</span></b>"
        ) in html
        assert "Flash déclenché" in build_detail_html("a.jpg", fired, ())

        not_fired = make_photo("b.jpg", flash_fired=False)
        html_not_fired = build_detail_html("b.jpg", not_fired, ())
        assert (
            f'<span style="color:{MUTED_COLOR};">Flash non déclenché</span>'
            in html_not_fired
        )

        unknown = make_photo("c.jpg", flash_fired=None)
        assert "Flash" not in build_detail_html("c.jpg", unknown, ())

    def test_exposure_ignores_invalid_values(self) -> None:
        photo = make_photo(
            "a.jpg",
            focal_length_mm=True,
            aperture_f=float("nan"),
            exposure_time_s=0.0,
            iso=False,
        )
        html = build_detail_html("a.jpg", photo, ())
        assert "ISO" not in html
        assert "f/" not in html

    def test_date_gps_and_altitude_rounding(self) -> None:
        moment = datetime(2024, 1, 26, 14, 32, 5)
        for altitude, expected in (
            (10.4, "alt.\u00a010\u00a0m"),
            (142.6, "alt.\u00a0143\u00a0m"),
            (-12.6, "alt.\u00a0-13\u00a0m"),
            (-0.4, "alt.\u00a00\u00a0m"),
        ):
            photo = make_photo(
                "a.jpg", datetime_original=moment, gps=make_gps(altitude_m=altitude)
            )
            html = build_detail_html("a.jpg", photo, ())
            assert f"26/01/2024 14:32:05 \u00b7 GPS ({expected})" in html

        incomplete = make_photo("b.jpg", gps_state=GpsState.INCOMPLETE)
        html_inc = build_detail_html("b.jpg", incomplete, ())
        assert '<span style="color:#e6ea08;">Sans date</span>' in html_inc
        assert "GPS incomplet" in html_inc

        absent = make_photo("c.jpg", datetime_original=None, gps_state=GpsState.ABSENT)
        html_abs = build_detail_html("c.jpg", absent, ())
        assert '<span style="color:#e6ea08;">Sans date</span>' in html_abs
        assert '<span style="color:#9aa3b2;">Sans GPS</span>' in html_abs

    def test_gear_line_normalizes_whitespace_and_omits_when_empty(self) -> None:
        photo = make_photo(
            "a.jpg", camera_make="Canon", camera_model="EOS R5", lens_model=" RF  24-105 "
        )
        assert "Canon EOS R5 \u00b7 RF 24-105" in build_detail_html("a.jpg", photo, ())

        no_gear = make_photo("a.jpg", camera_make=None, camera_model=None, lens_model="   ")
        html = build_detail_html("a.jpg", no_gear, ())
        assert "Canon" not in html
        assert "RF" not in html

    def test_findings_sorted_by_severity_with_recommendation(self) -> None:
        findings = (
            make_finding(
                "iso_high",
                Severity.INFORMATION,
                ("a.jpg",),
                message="ISO 3200",
            ),
            make_finding(
                "unreadable_file",
                Severity.PROBLEMATIQUE,
                ("a.jpg",),
                message="Fichier <illisible>",
                recommendation="Vérifier &\nremplacer",
            ),
        )
        html = build_detail_html("a.jpg", None, findings)
        assert html.index("Problématique") < html.index("Information")
        assert "</b> \u2794 Fichier &lt;illisible&gt;" in html
        assert "Fichier &lt;illisible&gt;" in html
        assert "Vérifier &amp;<br>remplacer" in html
        assert SEVERITY_COLORS["problematique"] in html

    def test_exif_coverage_uses_individual_missing_fields(self) -> None:
        finding = make_finding(
            "exif_coverage",
            Severity.ATTENTION,
            ("a.jpg",),
            scope=Scope.DATASET,
            message="Champs EXIF clés : absents ou incomplets sur 2 photographie(s) sur 5.",
            details={
                "missing_key_fields": {
                    "a.jpg": ("camera", "datetime_original"),
                    "b.jpg": ("focal_length_mm",),
                }
            },
        )
        html = build_detail_html("a.jpg", None, (finding,))
        assert (
            "Attention</span></b> \u2794 Champs EXIF clés manquants : Appareil, Date."
            in html
        )
        assert "sur 2 photographie(s) sur 5" not in html

    def test_exif_coverage_falls_back_to_aggregate_message_without_fields(self) -> None:
        finding = make_finding(
            "exif_coverage",
            Severity.ATTENTION,
            ("a.jpg",),
            scope=Scope.DATASET,
            message="Champs EXIF clés : absents ou incomplets sur 2 photographie(s) sur 5.",
        )
        html = build_detail_html("a.jpg", None, (finding,))
        assert "Champs EXIF clés : absents ou incomplets sur 2 photographie(s) sur 5." in html

    def test_subset_findings_use_individual_texts_and_recommendations(self) -> None:
        findings = (
            make_finding(
                "metadata_only_files",
                Severity.ATTENTION,
                ("a.jpg",),
                scope=Scope.DATASET,
                message="4 fichier(s) lisible(s) uniquement au niveau des métadonnées.",
                details={"file_results": {"a.jpg": "metadata_only"}},
                recommendation="Ces fichiers (souvent des RAW) ne sont pas décodables "
                "en pixels par l'application.",
            ),
            make_finding(
                "exif_analysis_incomplete",
                Severity.AVERTISSEMENT,
                ("a.jpg",),
                scope=Scope.DATASET,
                message="Analyse EXIF incomplète : ExifTool absent.",
                details={"cause": "ExifTool absent"},
                recommendation="Vérifiez l'installation d'ExifTool puis relancez l'analyse.",
            ),
            make_finding(
                "duplicate_exact",
                Severity.AVERTISSEMENT,
                ("a.jpg", "b.jpg"),
                scope=Scope.DATASET,
                message="Doublon binaire exact : 2 fichiers strictement identiques.",
                details={"files": ("a.jpg", "b.jpg")},
                recommendation="Vérifiez si ces fichiers sont des copies volontaires.",
            ),
            make_finding(
                "burst_series",
                Severity.INFORMATION,
                ("a.jpg",),
                scope=Scope.DATASET,
                message="2 série(s) de prises de vue en rafale détectée(s).",
                details={
                    "series": ({"length": 4, "files": ("a.jpg",)},),
                    "threshold_s": 1.0,
                },
            ),
            make_finding(
                "close_captures",
                Severity.INFORMATION,
                ("a.jpg",),
                scope=Scope.DATASET,
                message="3 paire(s) de prises de vue rapprochées.",
                details={"threshold_s": 1.0},
                recommendation="Un intervalle court n'est pas une preuve de doublon : "
                "il peut s'agir de vues successives utiles.",
            ),
        )
        html = build_detail_html("a.jpg", None, findings)
        assert "Fichier lisible uniquement au niveau des métadonnées." in html
        assert (
            "Ce fichier (souvent un RAW) n&#x27;est pas décodable en pixels par l&#x27;application."
            in html
        )
        assert "4 fichier(s)" not in html
        assert "Ces fichiers" not in html
        assert "Métadonnées EXIF non analysées : ExifTool absent." in html
        assert "Doublon binaire exact avec 1 autre(s) photographie(s)." in html
        assert "Vérifiez si ce fichier est une copie volontaire." in html
        assert "Vérifiez si ces fichiers" not in html
        assert (
            "Fait partie d&#x27;une série en rafale de 4 photographies "
            "(écart inférieur ou égal à 1\u00a0s)."
        ) in html
        assert (
            "Prise de vue rapprochée d&#x27;une autre photographie "
            "(écart inférieur ou égal à 1\u00a0s)."
        ) in html
        assert "3 paire(s)" not in html

    def test_profile_findings_are_not_listed(self) -> None:
        findings = (
            make_finding(
                "camera_summary",
                Severity.INFORMATION,
                ("a.jpg",),
                message="Un seul appareil",
            ),
            make_finding(
                "iso_high",
                Severity.ATTENTION,
                ("a.jpg",),
                message="ISO élevé",
            ),
        )
        html = build_detail_html("a.jpg", None, findings)
        assert "Un seul appareil" not in html
        assert "ISO élevé" in html

    def test_minority_section_hidden_when_homogeneous_or_without_groups(self) -> None:
        photos = (
            make_photo("a.jpg", camera_make="Canon", camera_model="EOS R5"),
            make_photo("b.jpg", camera_make="Canon", camera_model="EOS R5"),
        )
        groups = group_index(photos)
        assert "Particularités vs lot" not in build_detail_html(
            "a.jpg", photos[0], (), groups
        )
        assert "Particularités vs lot" not in build_detail_html(
            "a.jpg", photos[0], (), None
        )

    def test_minority_strict_15_percent_threshold(self) -> None:
        # 1 portrait sur 6 (16,7 %) : non signalé.
        six = [make_photo(f"l{i}.jpg") for i in range(5)] + [
            make_photo("p.jpg", orientation=Orientation.PORTRAIT)
        ]
        html_six = build_detail_html("p.jpg", six[-1], (), group_index(six))
        assert "Particularités vs lot" not in html_six

        # 1 portrait sur 7 (14,3 %) : signalé.
        seven = [make_photo(f"l{i}.jpg") for i in range(6)] + [
            make_photo("p.jpg", orientation=Orientation.PORTRAIT)
        ]
        html_seven = build_detail_html("p.jpg", seven[-1], (), group_index(seven))
        assert "Particularités vs lot" in html_seven
        assert "Orientation :" in html_seven
        assert "Portrait" in html_seven
        assert "1 photo (14,3\u00a0%)" in html_seven

        # Égalité exacte avec un seuil personnalisé : non signalé.
        ten = [make_photo(f"l{i}.jpg") for i in range(9)] + [
            make_photo("p.jpg", orientation=Orientation.PORTRAIT)
        ]
        g_ten = group_index(ten)
        assert "Particularités vs lot" not in build_detail_html(
            "p.jpg", ten[-1], (), g_ten, minority_share_threshold=0.10
        )
        assert "Particularités vs lot" not in build_detail_html(
            "p.jpg", ten[-1], (), g_ten, minority_share_threshold=0.0
        )
        # Seuil invalide -> repli sur 15 % (10 % < 15 % donc signalé).
        for bad_threshold in (True, float("nan"), -0.2, 1.5):
            assert "Particularités vs lot" in build_detail_html(
                "p.jpg", ten[-1], (), g_ten, minority_share_threshold=bad_threshold
            )

    def test_minority_sorted_white_balance_override_escaping_and_plural(self) -> None:
        photos = [
            make_photo(
                f"img_{i}.jpg",
                camera_make="Canon",
                camera_model="EOS R5",
                white_balance="Auto",
                format="JPEG",
            )
            for i in range(18)
        ]
        photos.extend(
            [
                make_photo(
                    "wb_1.jpg",
                    camera_make="Canon",
                    camera_model="EOS R5",
                    white_balance="Manual<&>",
                    format="JPEG",
                ),
                make_photo(
                    "wb_2.jpg",
                    camera_make="Canon",
                    camera_model="EOS R5",
                    white_balance="Manual<&>",
                    format="PNG",
                ),
            ]
        )
        html = build_detail_html(
            "wb_2.jpg",
            photos[-1],
            (),
            group_index(photos),
            focal_rounding_mm=True,  # bool rejeté -> repli DEFAULT_FOCAL_ROUNDING_MM
        )
        assert "Particularités vs lot" in html
        assert "Balance WB :" in html
        assert "Balance des blancs" not in html
        assert "Manual&lt;&amp;&gt;" in html
        assert "2 photos (10\u00a0%)" in html
        assert "1 photo (5\u00a0%)" in html
        # Plus rare en premier : Format (5 %) avant Balance WB (10 %).
        assert html.index("Format :") < html.index("Balance WB :")

    def test_minority_missing_value_muted_and_skipped_for_unreadable(self) -> None:
        photos = [
            make_photo(f"img_{i}.jpg", white_balance="Auto") for i in range(13)
        ]
        missing_wb = make_photo("miss.jpg", white_balance=None)
        unreadable = make_photo(
            "bad.jpg",
            format=None,
            width_raw=None,
            height_raw=None,
            read_result=ReadResult.UNREADABLE,
            white_balance=None,
        )
        all_photos = photos + [missing_wb, unreadable]
        groups = group_index(all_photos)

        html_miss = build_detail_html("miss.jpg", missing_wb, (), groups)
        assert "Particularités vs lot" in html_miss
        assert "Balance WB :" in html_miss
        assert (
            f'<span style="color:{MUTED_COLOR};font-style:italic;">Non renseigné</span>'
            in html_miss
        )

        html_bad = build_detail_html("bad.jpg", unreadable, (), groups)
        assert "Particularités vs lot" not in html_bad

    def test_no_link_to_profile_view(self) -> None:
        photo = make_photo("a.jpg")
        for html in (
            build_detail_html("a.jpg", photo, ()),
            build_detail_html("a.jpg", None, ()),
        ):
            assert 'href="profile"' not in html
            assert "Constats globaux et répartition" not in html
            assert "Répartition complète" not in html
            assert "Profil dataset" not in html