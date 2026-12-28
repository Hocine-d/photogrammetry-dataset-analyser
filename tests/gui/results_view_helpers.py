"""Helpers partagés des tests de résultats (non collectés).

Fabriques de photos typiques utilisées par le modèle, le tableau de bord, la
barre de filtres, la galerie et la table : ``photo_a`` (Canon complète avec
GPS), ``photo_b`` (Nikon datée) et ``broken`` (fichier illisible).
"""

from __future__ import annotations

from datetime import datetime

from core.models import GpsData, GpsState, ReadResult
from tests.factories import make_photo


def photo_a():
    return make_photo(
        "a.jpg",
        width_raw=4000,
        height_raw=3000,
        width_effective=4000,
        height_effective=3000,
        camera_make="Canon",
        camera_model="EOS R5",
        lens_model="RF24-105",
        focal_length_mm=35.0,
        aperture_f=2.8,
        iso=800,
        exposure_time_s=1 / 250,
        datetime_original=datetime(2026, 1, 1, 10, 0, 0),
        gps=GpsData(48.0, 2.0),
        gps_state=GpsState.OK,
        white_balance="Auto",
    )


def photo_b():
    return make_photo(
        "b.jpg",
        camera_make="Nikon",
        camera_model="Z7",
        focal_length_mm=50.0,
        datetime_original=datetime(2026, 1, 1, 10, 1, 0),
    )


def broken():
    return make_photo(
        "broken.jpg",
        read_result=ReadResult.UNREADABLE,
        read_error="fichier corrompu",
        camera_model=None,
        datetime_original=None,
        format=None,
        width_effective=None,
        height_effective=None,
        orientation=None,
    )
