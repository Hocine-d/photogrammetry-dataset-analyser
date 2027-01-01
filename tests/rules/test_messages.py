"""Tests des gabarits français et des formateurs (``rules/messages.py``)."""

from __future__ import annotations

import string
from datetime import datetime, timedelta, timezone

import pytest

from core.models import Finding, Scope, Severity
from rules.messages import (
    MESSAGES,
    NBSP,
    RuleMessages,
    fr_aperture,
    fr_datetime,
    fr_duration,
    fr_mm,
    fr_number,
    fr_percent,
    fr_seconds,
    fr_shutter,
    fr_volume,
    median,
    message_for,
    photo_texts_for,
    recommendation_for,
    round_to,
)

# ---------------------------------------------------------------------------
# Gabarits MESSAGES, message_for & recommendation_for
# ---------------------------------------------------------------------------


def test_messages_catalog_integrity_and_formatting() -> None:
    expected_ids = {
        "unreadable_file",
        "metadata_only_files",
        "metadata_only_files_photo",
        "metadata_only_files_unsupported",
        "exif_analysis_incomplete",
        "exif_analysis_incomplete_photo",
        "exif_warning",
        "exif_coverage",
        "exif_coverage_photo",
        "format_mix",
        "camera_summary",
        "multi_camera",
        "multi_lens",
        "focal_variation",
        "mixed_equipment",
        "mixed_orientation",
        "dimension_variation",
        "aperture_high",
        "iso_high",
        "slow_shutter",
        "flash_fired",
        "exposure_distribution",
        "white_balance_variation",
        "gps_coverage",
        "gps_incomplete",
        "capture_span",
        "close_captures",
        "close_captures_photo",
        "burst_series",
        "burst_series_photo",
        "time_regularity",
        "time_regularity_none",
        "duplicate_exact",
        "duplicate_exact_photo",
        "ignored_files",
    }
    assert set(MESSAGES.keys()) == expected_ids

    formatter = string.Formatter()
    sample_values = {
        "filename": "a.jpg",
        "count": 3,
        "cause": "ExifTool absent",
        "warnings": "tag inconnu",
        "summary": "incomplets",
        "fields": "Appareil, Focale",
        "aperture": "16",
        "threshold": "11",
        "iso": "3200",
        "exposure": "0,5 s",
        "median": "1/250 s",
        "usable": 2,
        "total": 4,
        "rate": "50",
        "base": "naive",
        "start": "1 janvier 2026",
        "end": "2 janvier 2026",
        "duration": "10 s",
        "pairs": 5,
        "min_length": 3,
        "coverage": "80",
        "others": 2,
        "length": 3,
    }

    for rule_id, entry in MESSAGES.items():
        assert isinstance(entry, RuleMessages)
        assert entry.message.strip() != ""

        fields = {
            name
            for _, name, _, _ in formatter.parse(entry.message)
            if name is not None and name != "NBSP"
        }
        kwargs = {k: sample_values[k] for k in fields}
        formatted = message_for(rule_id, **kwargs)
        assert "{" not in formatted and "}" not in formatted

        rec_fields = {
            name
            for _, name, _, _ in formatter.parse(entry.recommendation)
            if name is not None and name != "NBSP"
        }
        rec_kwargs = {k: sample_values[k] for k in rec_fields}
        rec = recommendation_for(rule_id, **rec_kwargs)
        assert isinstance(rec, str)
        assert "{" not in rec and "}" not in rec


def test_message_for_and_recommendation_for_errors_and_nbsp() -> None:
    msg = message_for("iso_high", iso="3200", threshold="1600")
    assert f"3200{NBSP}ISO" in msg
    assert f"1600{NBSP}ISO" in msg

    # Règle sans recommandation : retourne "" et ignore les arguments superflus
    assert recommendation_for("camera_summary", unused="x") == ""

    # Règle avec recommandation
    assert "bruit" in recommendation_for("iso_high")

    # rule_id inconnu -> KeyError dans les deux fonctions
    with pytest.raises(KeyError):
        message_for("rule_inexistante")
    with pytest.raises(KeyError):
        recommendation_for("rule_inexistante")

    # Paramètre manquant -> KeyError
    with pytest.raises(KeyError):
        message_for("iso_high", iso="3200")

    # NBSP réservé -> TypeError (si le gabarit est formaté)
    with pytest.raises(TypeError):
        message_for("iso_high", NBSP=" ", iso="3200", threshold="1600")
    with pytest.raises(TypeError):
        recommendation_for("iso_high", NBSP=" ")


def _dataset_finding(
    rule_id: str,
    *,
    message: str,
    details: dict | None = None,
    affected: tuple[str, ...] = ("a.jpg",),
    recommendation: str = "",
) -> Finding:
    return Finding(
        rule_id=rule_id,
        severity=Severity.ATTENTION,
        scope=Scope.DATASET,
        message=message,
        details=details or {},
        affected_files=affected,
        recommendation=recommendation,
    )


def test_photo_texts_for_individualizes_subset_findings() -> None:
    coverage = _dataset_finding(
        "exif_coverage",
        message="Champs EXIF clés : absents ou incomplets sur 2 photographie(s) sur 3.",
        details={
            "missing_key_fields": {
                "a.jpg": ("camera", "datetime_original"),
                "b.jpg": ("focal_length_mm",),
            }
        },
        affected=("a.jpg", "b.jpg"),
        recommendation="Reco agrégée.",
    )
    assert photo_texts_for(coverage, "a.jpg") == (
        "Champs EXIF clés manquants : Appareil, Date.",
        "Reco agrégée.",
    )
    assert photo_texts_for(coverage, "b.jpg")[0] == "Champs EXIF clés manquants : Focale."

    metadata = _dataset_finding(
        "metadata_only_files",
        message="4 fichier(s) lisible(s) uniquement au niveau des métadonnées.",
        details={
            "file_results": {
                "a.jpg": "metadata_only",
                "b.xyz": "unsupported",
            }
        },
        affected=("a.jpg", "b.xyz"),
        recommendation="Ces fichiers ne sont pas décodables en pixels.",
    )
    assert photo_texts_for(metadata, "a.jpg") == (
        "Fichier lisible uniquement au niveau des métadonnées.",
        "Ce fichier (souvent un RAW) n'est pas décodable en pixels par l'application.",
    )
    assert photo_texts_for(metadata, "b.xyz") == (
        "Format non pris en charge par l'application.",
        "Ce fichier (souvent un RAW) n'est pas décodable en pixels par l'application.",
    )

    incomplete = _dataset_finding(
        "exif_analysis_incomplete",
        message="Analyse EXIF incomplète : ExifTool absent.",
        details={"cause": "ExifTool absent"},
        recommendation="Vérifiez l'installation d'ExifTool puis relancez l'analyse.",
    )
    assert photo_texts_for(incomplete, "a.jpg") == (
        "Métadonnées EXIF non analysées : ExifTool absent.",
        "Vérifiez l'installation d'ExifTool puis relancez l'analyse.",
    )

    duplicate = _dataset_finding(
        "duplicate_exact",
        message="Doublon binaire exact : 3 fichiers strictement identiques.",
        details={"files": ("a.jpg", "b.jpg", "c.jpg")},
        affected=("a.jpg", "b.jpg", "c.jpg"),
        recommendation="Vérifiez si ces fichiers sont des copies volontaires.",
    )
    assert photo_texts_for(duplicate, "b.jpg") == (
        "Doublon binaire exact avec 2 autre(s) photographie(s).",
        "Vérifiez si ce fichier est une copie volontaire.",
    )

    burst = _dataset_finding(
        "burst_series",
        message="2 série(s) de prises de vue en rafale détectée(s) (3 photographies ou plus).",
        details={
            "series": (
                {"length": 3, "files": ("a.jpg", "b.jpg", "c.jpg")},
                {"length": 4, "files": ("x.jpg", "y.jpg", "z.jpg", "w.jpg")},
            ),
            "threshold_s": 1.0,
        },
        affected=("a.jpg", "b.jpg", "c.jpg", "x.jpg", "y.jpg", "z.jpg", "w.jpg"),
    )
    assert photo_texts_for(burst, "c.jpg") == (
        (
            "Fait partie d'une série en rafale de 3 photographies "
            f"(écart inférieur ou égal à 1{NBSP}s)."
        ),
        "",
    )

    close = _dataset_finding(
        "close_captures",
        message="1 paire(s) de prises de vue rapprochées dans la cohorte « naive ».",
        details={"threshold_s": 0.5},
        affected=("a.jpg", "b.jpg"),
        recommendation="Un intervalle court n'est pas une preuve de doublon.",
    )
    assert photo_texts_for(close, "a.jpg") == (
        (
            "Prise de vue rapprochée d'une autre photographie "
            f"(écart inférieur ou égal à 0,5{NBSP}s)."
        ),
        "Un intervalle court n'est pas une preuve de doublon.",
    )


def test_photo_texts_for_falls_back_to_finding_texts() -> None:
    finding = _dataset_finding(
        "exif_coverage",
        message="Champs EXIF clés : absents ou incomplets sur 2 photographie(s) sur 3.",
        details={"missing_key_fields": {"a.jpg": ("camera",)}},
        affected=("a.jpg",),
        recommendation="Reco agrégée.",
    )
    # Photo hors affected_files ou absente des données structurées : repli.
    assert photo_texts_for(finding, "c.jpg") == (finding.message, "Reco agrégée.")
    assert photo_texts_for(
        _dataset_finding("metadata_only_files", message="Message agrégé."), "a.jpg"
    ) == ("Message agrégé.", "")
    other = Finding(
        rule_id="iso_high",
        severity=Severity.ATTENTION,
        scope=Scope.PHOTO,
        message="Sensibilité élevée.",
        recommendation="Reco photo.",
    )
    assert photo_texts_for(other, "a.jpg") == ("Sensibilité élevée.", "Reco photo.")


# ---------------------------------------------------------------------------
# Formateurs numériques, focales, secondes, ouvertures, pourcentages
# ---------------------------------------------------------------------------


def test_fr_number_formatting_and_documented_quirks() -> None:
    assert fr_number(0) == "0"
    assert fr_number(8.0) == "8"
    assert fr_number(-5.0) == "-5"
    assert fr_number(24.5) == "24,5"
    assert fr_number(1.26, decimals=1) == "1,3"
    assert fr_number(1.2001, decimals=2) == "1,2"
    assert fr_number(1234.5, decimals=1) == "1234,5"  # sans séparateur de milliers

    # Défauts documentés dans rules/messages.py (à préserver tant qu'ils ne sont pas corrigés)
    assert fr_number(10.4, decimals=0) == "1"
    assert fr_number(0.4, decimals=0) == ""
    assert fr_number(-0.01, decimals=1) == "-0"


def test_fr_mm_seconds_aperture_and_percent() -> None:
    assert fr_mm(35) == f"35{NBSP}mm"
    assert fr_mm(24.5) == f"24,5{NBSP}mm"

    assert fr_seconds(0.5) == f"0,5{NBSP}s"
    assert fr_seconds(2.0) == f"2{NBSP}s"
    assert fr_seconds(0.125, decimals=3) == f"0,125{NBSP}s"

    assert fr_aperture(8.0) == "f/8"
    assert fr_aperture(1.4) == "f/1,4"
    assert " " not in fr_aperture(2.8)

    assert fr_percent(0.256) == f"25,6{NBSP}%"
    assert fr_percent(1.0) == f"100{NBSP}%"
    assert fr_percent(0.0) == f"0{NBSP}%"


# ---------------------------------------------------------------------------
# Durées, dates & vitesses d'obturation
# ---------------------------------------------------------------------------


def test_fr_duration_boundaries() -> None:
    assert fr_duration(-3.2) == f"0{NBSP}s"
    assert fr_duration(0.0) == f"0{NBSP}s"
    assert fr_duration(12.5) == f"12,5{NBSP}s"
    assert fr_duration(12.04) == f"12{NBSP}s"
    assert fr_duration(45.0) == f"45{NBSP}s"
    assert fr_duration(59.94) == f"59,9{NBSP}s"
    assert fr_duration(59.97) == f"60{NBSP}s"

    assert fr_duration(60.0) == f"1{NBSP}min{NBSP}00{NBSP}s"
    assert fr_duration(750.0) == f"12{NBSP}min{NBSP}30{NBSP}s"
    assert fr_duration(119.6) == f"2{NBSP}min{NBSP}00{NBSP}s"
    assert fr_duration(3599.0) == f"59{NBSP}min{NBSP}59{NBSP}s"

    assert fr_duration(3600.0) == f"1{NBSP}h{NBSP}00{NBSP}min{NBSP}00{NBSP}s"
    assert fr_duration(4092.0) == f"1{NBSP}h{NBSP}08{NBSP}min{NBSP}12{NBSP}s"
    assert fr_duration(47 * 3600 + 59 * 60 + 59) == (
        f"47{NBSP}h{NBSP}59{NBSP}min{NBSP}59{NBSP}s"
    )

    assert fr_duration(48 * 3600) == f"2{NBSP}j{NBSP}00{NBSP}h{NBSP}00{NBSP}min"
    assert fr_duration(2 * 86400 + 3 * 3600 + 7 * 60 + 37) == (
        f"2{NBSP}j{NBSP}03{NBSP}h{NBSP}07{NBSP}min"
    )
    assert fr_duration(60 * 86400) == f"60{NBSP}j{NBSP}00{NBSP}h{NBSP}00{NBSP}min"

    assert fr_duration(60 * 86400 + 1) == f"≈{NBSP}2{NBSP}mois"
    assert fr_duration(61 * 86400) == f"≈{NBSP}2{NBSP}mois et 1{NBSP}jour"
    assert fr_duration(75 * 86400) == f"≈{NBSP}2{NBSP}mois et 15{NBSP}jours"
    assert fr_duration(90 * 86400) == f"≈{NBSP}3{NBSP}mois"
    assert fr_duration(364 * 86400) == f"≈{NBSP}12{NBSP}mois et 4{NBSP}jours"
    assert fr_duration(365 * 86400) == f"≈{NBSP}1{NBSP}an"
    assert fr_duration(366 * 86400) == f"≈{NBSP}1{NBSP}an et 1{NBSP}jour"
    assert fr_duration(395 * 86400) == f"≈{NBSP}1{NBSP}an, 1{NBSP}mois"
    assert fr_duration(730 * 86400) == f"≈{NBSP}2{NBSP}ans"
    assert fr_duration(107029 * 3600 + 7 * 60 + 37) == (
        f"≈{NBSP}12{NBSP}ans, 2{NBSP}mois et 19{NBSP}jours"
    )


def test_fr_datetime_months_padding_and_ignored_tz_or_microseconds() -> None:
    dt = datetime(
        2024, 1, 26, 23, 5, 13, microsecond=987654, tzinfo=timezone(timedelta(hours=2))
    )
    assert fr_datetime(dt) == (
        f"26 janvier 2024 à 23{NBSP}h{NBSP}05{NBSP}min{NBSP}13{NBSP}s"
    )

    expected_months = (
        "janvier", "février", "mars", "avril", "mai", "juin",
        "juillet", "août", "septembre", "octobre", "novembre", "décembre",
    )
    for month_idx, month_name in enumerate(expected_months, start=1):
        rendered = fr_datetime(datetime(2026, month_idx, 5, 8, 9, 4))
        assert f"5 {month_name} 2026 à 08{NBSP}h{NBSP}09{NBSP}min{NBSP}04{NBSP}s" == rendered


def test_fr_shutter_fractions_boundaries_and_fallbacks() -> None:
    assert fr_shutter(0.0) == "—"
    assert fr_shutter(-0.5) == "—"

    # Fractions acceptées : 3 <= d <= 8000 et |t*d - 1| < 0.01
    assert fr_shutter(1.0 / 250.0) == f"1/250{NBSP}s"
    assert fr_shutter(1.0 / 3.0) == f"1/3{NBSP}s"
    assert fr_shutter(1.0 / 8000.0) == f"1/8000{NBSP}s"

    # Dénominateurs < 3 exclus (1/2 s -> 0,5 s ; 0,4 s -> d=2 -> 0,4 s)
    assert fr_shutter(0.5) == f"0,5{NBSP}s"
    assert fr_shutter(0.4) == f"0,4{NBSP}s"
    assert fr_shutter(1.0) == f"1{NBSP}s"

    # Écart à la fraction >= 0,01 -> affichage décimal
    assert fr_shutter(0.37) == f"0,37{NBSP}s"  # d=3, |0.37*3 - 1| = 0.11 >= 0.01

    # Dénominateur > 8000 -> affichage décimal arrondi à 2 décimales ("0 s")
    assert fr_shutter(1.0 / 9000.0) == f"0{NBSP}s"


# ---------------------------------------------------------------------------
# Volumes binaires (fr_volume)
# ---------------------------------------------------------------------------


def test_fr_volume_units_singular_plural_and_rounding_promotion() -> None:
    assert fr_volume(-50) == f"0{NBSP}octet"
    assert fr_volume(0) == f"0{NBSP}octet"
    assert fr_volume(1) == f"1{NBSP}octet"
    assert fr_volume(2) == f"2{NBSP}octets"
    assert fr_volume(1023) == f"1023{NBSP}octets"

    assert fr_volume(1024) == f"1,0{NBSP}Ko"
    assert fr_volume(1536) == f"1,5{NBSP}Ko"

    # Passage d'unité vérifié APRÈS arrondi : jamais "1024,0 Ko", "1024,0 Mo" ou "1024,00 Go"
    assert fr_volume(1024 ** 2 - 1) == f"1,0{NBSP}Mo"
    assert fr_volume(1024 ** 3 - 1) == f"1,00{NBSP}Go"
    assert fr_volume(1024 ** 4 - 1) == f"1,00{NBSP}To"

    # Au-delà de 1024 To, l'affichage reste en To
    assert fr_volume(2048 * (1024 ** 4)) == f"2048,00{NBSP}To"


# ---------------------------------------------------------------------------
# Utilitaires numériques (median & round_to)
# ---------------------------------------------------------------------------


def test_median_and_round_to() -> None:
    empty_values: list[float] = []
    assert median([]) is None
    assert median(x for x in empty_values) is None
    assert median([42]) == 42.0
    assert isinstance(median([42]), float)
    assert median([30, 10, 20]) == 20.0
    assert median([4, 1, 3, 2]) == 2.5

    assert round_to(24.34, 0.1) == pytest.approx(24.3)
    assert round_to(24.36, 0.1) == pytest.approx(24.4)
    assert round_to(12.0, 5.0) == 10.0
    assert round_to(12.5, 5.0) == 10.0  # arrondi au pair (12.5/5 = 2.5 -> 2)
    assert round_to(24.37, 0.0) == 24.37
    assert round_to(24.37, -1.0) == 24.37