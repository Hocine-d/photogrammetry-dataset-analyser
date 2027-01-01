"""Tests du profil du dataset (rules.profile)."""

from __future__ import annotations

from datetime import datetime

import pytest

from core.models import GpsData, GpsState, Orientation
from rules.profile import (
    DEFAULT_FOCAL_ROUNDING_MM,
    GROUP_KINDS,
    KIND_FILTER_LABELS,
    KIND_TITLES,
    UNSPECIFIED_LABEL,
    build_groups,
    group_key,
    has_summary_metadata,
    photo_groups,
)
from tests.factories import make_photo


def test_group_key_for_each_kind() -> None:
    photo = make_photo(
        camera_make="Canon",
        camera_model="Canon EOS R5",
        lens_model="RF 24-70mm",
        focal_length_mm=35.0,
        width_effective=6000,
        height_effective=4000,
        orientation=Orientation.PORTRAIT,
        format="JPEG",
        white_balance="Auto",
        gps=GpsData(48.5, 2.3),
        gps_state=GpsState.OK,
    )
    assert group_key(photo, "camera") == "canon eos r5"
    assert group_key(photo, "lens") == "rf 24-70mm"
    assert group_key(photo, "focal") == 35.0
    assert group_key(photo, "dimensions") == (6000, 4000)
    assert group_key(photo, "orientation") == "portrait"
    assert group_key(photo, "format") == "JPEG"
    assert group_key(photo, "white_balance") == "auto"
    assert group_key(photo, "gps") == "usable"


def test_group_key_none_when_data_is_absent() -> None:
    photo = make_photo(orientation=None, format=None)
    assert group_key(photo, "camera") is None
    assert group_key(photo, "lens") is None
    assert group_key(photo, "focal") is None
    assert group_key(photo, "orientation") is None
    assert group_key(photo, "format") is None
    assert group_key(photo, "white_balance") is None


def test_gps_group_states() -> None:
    assert group_key(make_photo(), "gps") == "absent"
    assert group_key(make_photo(gps_state=GpsState.INCOMPLETE), "gps") == "incomplete"
    assert (
        group_key(make_photo(gps=GpsData(1.0, 2.0), gps_state=GpsState.OK), "gps")
        == "usable"
    )
    # État « ok » sans coordonnées : has_gps est faux, donc pas « usable ».
    assert group_key(make_photo(gps_state=GpsState.OK), "gps") == "absent"


def test_has_summary_metadata_matches_dashboard_definition() -> None:
    assert has_summary_metadata(make_photo()) is False
    assert has_summary_metadata(make_photo(camera_model="X")) is True
    assert has_summary_metadata(make_photo(focal_length_mm=35.0)) is True
    assert has_summary_metadata(
        make_photo(datetime_original=datetime(2026, 1, 1, 10, 0))
    ) is True
    # Objectif, ouverture, ISO, vitesse et GPS ne comptent pas dans cette carte.
    assert has_summary_metadata(
        make_photo(
            lens_model="RF24-105",
            aperture_f=2.8,
            iso=100,
            exposure_time_s=0.01,
            gps=GpsData(48.0, 2.0),
            gps_state=GpsState.OK,
        )
    ) is False


def test_unknown_kind_is_rejected() -> None:
    with pytest.raises(ValueError, match="Critère de groupe inconnu"):
        group_key(make_photo(), "unknown")


def test_photo_groups_returns_all_kinds_in_order() -> None:
    groups = photo_groups(make_photo())
    assert [kind for kind, _key, _label in groups] == [kind for kind, _title in GROUP_KINDS]

    by_kind = {kind: (key, label) for kind, key, label in groups}
    assert by_kind["camera"] == (None, UNSPECIFIED_LABEL)
    assert by_kind["lens"] == (None, UNSPECIFIED_LABEL)
    assert by_kind["dimensions"] == ((100, 50), "100×50")
    assert by_kind["orientation"] == ("landscape", "Paysage")
    assert by_kind["format"] == ("JPEG", "JPEG")
    assert by_kind["gps"] == ("absent", "Sans GPS")


def test_titles_and_filter_labels_cover_all_kinds() -> None:
    kinds = {kind for kind, _title in GROUP_KINDS}
    assert set(KIND_TITLES) == kinds
    assert set(KIND_FILTER_LABELS) == kinds


def test_build_groups_counts_shares_and_ordering() -> None:
    photos = (
        make_photo("a.jpg", camera_make="Canon", camera_model="Canon EOS R5", lens_model="RF 24-70"),
        make_photo("b.jpg", camera_make="Canon", camera_model="EOS R5", lens_model="RF 24-70"),
        make_photo("c.jpg", camera_make="Nikon", camera_model="D850"),
    )
    groups = build_groups(photos)

    cameras = groups["camera"]
    assert [(group.label, group.count) for group in cameras] == [
        ("Canon EOS R5", 2),
        ("Nikon D850", 1),
    ]
    assert cameras[0].share == pytest.approx(2 / 3)
    assert cameras[1].share == pytest.approx(1 / 3)

    lenses = groups["lens"]
    assert lenses[-1].key is None
    assert lenses[-1].label == UNSPECIFIED_LABEL
    assert lenses[-1].count == 1


def test_white_balance_groups_ignore_case_and_extra_spaces() -> None:
    photos = (
        make_photo("a.jpg", white_balance="auto"),
        make_photo("b.jpg", white_balance="AUTO"),
        make_photo("c.jpg", white_balance=" Auto "),
        make_photo("d.jpg", white_balance="Manual"),
        make_photo("e.jpg", white_balance=None),
    )
    # La clé d'appartenance est normalisée : le filtre de groupe accepte les
    # trois variantes de casse.
    assert {group_key(photo, "white_balance") for photo in photos[:3]} == {"auto"}

    groups = build_groups(photos)["white_balance"]
    assert [(group.key, group.label, group.count) for group in groups] == [
        ("auto", "auto", 3),
        ("manual", "Manual", 1),
        (None, UNSPECIFIED_LABEL, 1),
    ]
    # Le libellé par photographie reste la valeur brute.
    assert ("white_balance", "auto", "AUTO") in photo_groups(photos[1])
    assert ("white_balance", "auto", " Auto ") in photo_groups(photos[2])


def test_build_groups_empty_dataset() -> None:
    groups = build_groups(())
    assert set(groups) == {kind for kind, _title in GROUP_KINDS}
    assert all(value == () for value in groups.values())


def test_focal_rounding_groups_values() -> None:
    photos = (
        make_photo("a.jpg", focal_length_mm=35.04),
        make_photo("b.jpg", focal_length_mm=35.06),
    )
    fine = build_groups(photos, focal_rounding_mm=0.1)["focal"]
    coarse = build_groups(photos, focal_rounding_mm=1.0)["focal"]

    assert sorted(group.key for group in fine) == [35.0, 35.1]
    assert {group.key: group.label for group in fine} == {
        35.0: "35\u00a0mm",
        35.1: "35,1\u00a0mm",
    }
    assert [(group.key, group.count) for group in coarse] == [(35.0, 2)]


def test_default_focal_rounding_is_tenth_of_millimeter() -> None:
    assert DEFAULT_FOCAL_ROUNDING_MM == 0.1
