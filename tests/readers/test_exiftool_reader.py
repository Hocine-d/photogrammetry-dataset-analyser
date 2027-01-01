"""Tests de l'extraction EXIF via ExifTool (readers.exiftool_reader)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import cast

import pytest

from core.exceptions import ExifToolError, ExifToolTimeoutError
from core.models import GpsState
from readers.exiftool_client import ExifToolClient
from readers.exiftool_reader import (
    ExifData,
    clean_text,
    normalize_exif_object,
    parse_exif_datetime,
    parse_offset,
    read_exif_metadata,
)


class TestCleanText:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (None, None),
            ("", None),
            ("   ", None),
            ("  Canon   EOS   R5  ", "Canon EOS R5"),
            ("Canon\nEOS\tR5", "Canon EOS R5"),
            (12, "12"),
        ],
    )
    def test_clean_text(self, value: object, expected: str | None) -> None:
        assert clean_text(value) == expected


class TestParseDatetime:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("2024:01:26 23:05:13", datetime(2024, 1, 26, 23, 5, 13)),
            ("2024-01-26 23:05:13", datetime(2024, 1, 26, 23, 5, 13)),
            ("  2024:01:26 23:05:13  ", datetime(2024, 1, 26, 23, 5, 13)),
            ("2024:13:01 10:00:00", None),
            ("0000:00:00 00:00:00", None),
            ("", None),
            (None, None),
            (True, None),
            ("pas une date", None),
        ],
    )
    def test_parse_exif_datetime(self, raw: object, expected: datetime | None) -> None:
        assert parse_exif_datetime(raw) == expected

    def test_date_stays_naive(self) -> None:
        parsed = parse_exif_datetime("2024:01:26 23:05:13")
        assert parsed is not None
        assert parsed.tzinfo is None


class TestParseOffset:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("+01:00", timezone(timedelta(hours=1))),
            ("-05:30", timezone(-timedelta(hours=5, minutes=30))),
            ("+00:00", UTC),
            ("0100", None),
            ("UTC", None),
            (None, None),
        ],
    )
    def test_parse_offset(self, raw: object, expected: timezone | None) -> None:
        assert parse_offset(raw) == expected


class TestNormalizeExifObject:
    def test_complete_object(self) -> None:
        data = normalize_exif_object(
            {
                "Make": " Canon ",
                "Model": "Canon   EOS R5",
                "LensModel": "RF 24-70mm F2.8",
                "FocalLength": "35.0",
                "FocalLengthIn35mmFormat": 52.5,
                "FNumber": 2.8,
                "ISO": 400,
                "ExposureTime": "0.005",
                "DateTimeOriginal": "2024:01:26 23:05:13",
                "OffsetTimeOriginal": "+01:00",
                "SubSecTimeOriginal": "123",
                "Orientation": 6,
                "WhiteBalance": 0,
                "Flash": 5,
                "GPSLatitude": 48.8584,
                "GPSLongitude": 2.2945,
                "GPSAltitude": 35.0,
                "FileType": "JPEG",
                "ImageWidth": 6000,
                "ImageHeight": 4000,
            },
            "photos/a.jpg",
        )

        assert isinstance(data, ExifData)
        assert data.relative_path == "photos/a.jpg"
        assert data.make == "Canon"
        assert data.model == "Canon EOS R5"
        assert data.lens_model == "RF 24-70mm F2.8"
        assert data.focal_length_mm == 35.0
        assert data.focal_length_35mm == 52.5
        assert data.aperture_f == 2.8
        assert data.iso == 400
        assert data.exposure_time_s == 0.005
        assert data.datetime_original == datetime(
            2024, 1, 26, 23, 5, 13, tzinfo=timezone(timedelta(hours=1))
        )
        assert data.offset_raw == "+01:00"
        assert data.subsec == "123"
        assert data.orientation_tag == 6
        assert data.white_balance == "Auto"
        assert data.flash_fired is True
        assert data.gps is not None
        assert data.gps.latitude == pytest.approx(48.8584)
        assert data.gps.longitude == pytest.approx(2.2945)
        assert data.gps.altitude_m == pytest.approx(35.0)
        assert data.gps_state == GpsState.OK
        assert data.file_type == "JPEG"
        assert data.width == 6000
        assert data.height == 4000
        assert data.warnings == ()

    def test_file_type_is_uppercased(self) -> None:
        assert normalize_exif_object({"FileType": " jpeg "}, "a.jpg").file_type == "JPEG"
        assert normalize_exif_object({"FileType": "Pdf"}, "b.pdf").file_type == "PDF"
        assert normalize_exif_object({}, "c.jpg").file_type is None

    def test_missing_values_stay_none(self) -> None:
        data = normalize_exif_object({}, "a.jpg")
        assert data.make is None
        assert data.model is None
        assert data.focal_length_mm is None
        assert data.aperture_f is None
        assert data.iso is None
        assert data.exposure_time_s is None
        assert data.datetime_original is None
        assert data.datetime_raw is None
        assert data.datetime_parse_failed is False
        assert data.orientation_tag is None
        assert data.flash_fired is None
        assert data.gps is None
        assert data.gps_state == GpsState.ABSENT

    def test_invalid_numeric_values_are_none(self) -> None:
        data = normalize_exif_object(
            {
                "FocalLength": 0,
                "FNumber": -1.0,
                "ExposureTime": "abc",
                "ISO": 0,
                "ImageWidth": 0,
            },
            "a.jpg",
        )
        assert data.focal_length_mm is None
        assert data.aperture_f is None
        assert data.exposure_time_s is None
        assert data.iso is None
        assert data.width is None

    def test_extreme_and_nonintegral_numeric_values_are_not_truncated(self) -> None:
        data = normalize_exif_object(
            {
                "FocalLength": 10**400,
                "ImageWidth": 10**400,
                "ISO": 10**400,
                "WhiteBalance": 10**400,
                "Flash": 10**400,
            },
            "a.jpg",
        )
        assert data.focal_length_mm is None
        assert data.width is None
        assert data.iso is None
        assert data.white_balance is None
        assert data.flash_fired is None

        nonintegral = normalize_exif_object(
            {
                "ISO": 1.9,
                "ImageWidth": 0.9,
                "Orientation": 6.5,
                "WhiteBalance": 1.9,
                "Flash": 1.9,
            },
            "a.jpg",
        )
        assert nonintegral.iso is None
        assert nonintegral.width is None
        assert nonintegral.orientation_tag is None
        assert nonintegral.white_balance == "1.9"
        assert nonintegral.flash_fired is None

    def test_iso_falls_back_to_photographic_sensitivity(self) -> None:
        data = normalize_exif_object({"PhotographicSensitivity": "200"}, "a.jpg")
        assert data.iso == 200

    def test_iso_prefers_iso_key(self) -> None:
        data = normalize_exif_object(
            {"ISO": 100, "PhotographicSensitivity": 200}, "a.jpg"
        )
        assert data.iso == 100

    def test_invalid_datetime_is_kept_for_diagnosis(self) -> None:
        data = normalize_exif_object({"DateTimeOriginal": "2024:99:99 25:00:00"}, "a.jpg")
        assert data.datetime_original is None
        assert data.datetime_raw == "2024:99:99 25:00:00"
        assert data.datetime_parse_failed is True

    def test_unreadable_offset_leaves_naive_datetime(self) -> None:
        data = normalize_exif_object(
            {"DateTimeOriginal": "2024:01:26 23:05:13", "OffsetTimeOriginal": "CET"},
            "a.jpg",
        )
        assert data.datetime_original == datetime(2024, 1, 26, 23, 5, 13)
        assert data.datetime_original.tzinfo is None

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (0, "Auto"),
            (1, "Manual"),
            (2, "2"),
            (0.9, "0.9"),
            (1.9, "1.9"),
            ("  Daylight ", "Daylight"),
            (None, None),
        ],
    )
    def test_white_balance_mapping(self, raw: object, expected: str | None) -> None:
        assert normalize_exif_object({"WhiteBalance": raw}, "a.jpg").white_balance == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (0, False),
            ("0", False),
            (16, False),
            (24, False),
            (32, False),
            (0.0, False),
            (88, False),
            (1, True),
            ("1", True),
            (5, True),
            (7, True),
            (9, True),
            (13, True),
            (15, True),
            (25, True),
            (29, True),
            (31, True),
            (65, True),
            (95, True),
            (None, None),
            ("", None),
            ("Fired", None),
            (True, None),
            (False, None),
            (-1, None),
            (128, None),
            (0x21, None),
            (1.5, None),
            (float("nan"), None),
            (float("inf"), None),
            (10**400, None),
        ],
    )
    def test_flash_fired_mapping(self, raw: object, expected: bool | None) -> None:
        assert normalize_exif_object({"Flash": raw}, "a.jpg").flash_fired is expected

    def test_flash_missing_is_none(self) -> None:
        assert normalize_exif_object({}, "a.jpg").flash_fired is None

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [(1, 1), (8, 8), (0, None), (9, None), ("6", 6), (True, None), (None, None)],
    )
    def test_orientation_range(self, raw: object, expected: int | None) -> None:
        assert normalize_exif_object({"Orientation": raw}, "a.jpg").orientation_tag == expected

    def test_warnings_and_errors_are_collected(self) -> None:
        data = normalize_exif_object(
            {"Warning": ["w1", ""], "Error": "e1"}, "a.jpg"
        )
        assert data.warnings == ("w1", "e1")


class TestGpsStates:
    def test_absent_when_no_gps_key(self) -> None:
        assert normalize_exif_object({}, "a.jpg").gps_state == GpsState.ABSENT

    def test_incomplete_when_one_coordinate_is_missing(self) -> None:
        data = normalize_exif_object({"GPSLatitude": 48.0}, "a.jpg")
        assert data.gps is None
        assert data.gps_state == GpsState.INCOMPLETE

    def test_null_island_is_incomplete(self) -> None:
        data = normalize_exif_object(
            {"GPSLatitude": 0, "GPSLongitude": 0}, "a.jpg"
        )
        assert data.gps is None
        assert data.gps_state == GpsState.INCOMPLETE

    def test_equator_alone_is_valid(self) -> None:
        data = normalize_exif_object(
            {"GPSLatitude": 0, "GPSLongitude": 12.5}, "a.jpg"
        )
        assert data.gps is not None
        assert data.gps.latitude == 0.0
        assert data.gps_state == GpsState.OK

    def test_out_of_range_is_incomplete(self) -> None:
        data = normalize_exif_object(
            {"GPSLatitude": 91.0, "GPSLongitude": 2.0}, "a.jpg"
        )
        assert data.gps is None
        assert data.gps_state == GpsState.INCOMPLETE

    def test_out_of_range_warning_omits_exact_coordinates(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("WARNING", logger="readers.exiftool_reader"):
            data = normalize_exif_object(
                {"GPSLatitude": 91.234567, "GPSLongitude": -2.345678}, "a.jpg"
            )
        assert data.gps is None
        assert data.gps_state == GpsState.INCOMPLETE
        assert "hors bornes" in caplog.text
        assert "91.234567" not in caplog.text
        assert "-2.345678" not in caplog.text

    def test_southern_and_western_coordinates_keep_sign(self) -> None:
        data = normalize_exif_object(
            {"GPSLatitude": -33.86, "GPSLongitude": -151.21, "GPSAltitude": -5},
            "a.jpg",
        )
        assert data.gps is not None
        assert data.gps.latitude == pytest.approx(-33.86)
        assert data.gps.longitude == pytest.approx(-151.21)
        assert data.gps.altitude_m == pytest.approx(-5.0)

    @pytest.mark.parametrize(
        "obj",
        [
            {"GPSAltitude": 120.0},
            {"GPSImgDirection": 180.0},
            {"GPSImgDirection": 0.0, "GPSImgDirectionRef": "T"},
            {"GPSLatitudeRef": "N"},
            {"GPSDOP": 1.2},
        ],
    )
    def test_other_non_empty_gps_tags_are_incomplete(self, obj: dict) -> None:
        data = normalize_exif_object(obj, "a.jpg")
        assert data.gps is None
        assert data.gps_state == GpsState.INCOMPLETE

    def test_empty_gps_tags_are_absent(self) -> None:
        data = normalize_exif_object(
            {
                "GPSLatitude": None,
                "GPSLongitude": "",
                "GPSAltitude": "  ",
                "GPSImgDirection": "undef",
            },
            "a.jpg",
        )
        assert data.gps is None
        assert data.gps_state == GpsState.ABSENT


class FakeClient:
    def __init__(self, batch_size: int = 2, payload_for=None) -> None:
        self.available = True
        self.batch_size = batch_size
        self.calls: list[list[str]] = []
        self._payload_for = payload_for or self._default_payload

    @staticmethod
    def _default_payload(batch: list[Path]) -> list[dict]:
        return [{"SourceFile": str(path), "Make": "Canon"} for path in batch]

    def read_json_batch(self, paths):
        batch = list(paths)
        self.calls.append([path.name for path in batch])
        return self._payload_for(batch)


def _fake_client(client: FakeClient) -> ExifToolClient:
    """Adapte le double au paramètre concret sans modifier l'API de production."""
    return cast(ExifToolClient, client)


class TestReadExifMetadata:
    def test_missing_client_is_limited_mode(self) -> None:
        result = read_exif_metadata(Path("."), [Path("a.jpg")], None)
        assert result.data == {}
        assert result.status.available is False
        assert "mode limité" in (result.status.cause or "")

    def test_unavailable_client_is_limited_mode(self) -> None:
        client = FakeClient()
        client.available = False
        result = read_exif_metadata(Path("."), [Path("a.jpg")], _fake_client(client))
        assert result.data == {}
        assert result.status.available is False

    def test_files_are_batched_by_client_batch_size(self, tmp_path: Path) -> None:
        candidates = [tmp_path / f"p{index}.jpg" for index in range(5)]
        client = FakeClient(batch_size=2)
        result = read_exif_metadata(tmp_path, candidates, _fake_client(client), max_workers=1)

        assert client.calls == [["p0.jpg", "p1.jpg"], ["p2.jpg", "p3.jpg"], ["p4.jpg"]]
        assert set(result.data) == {path.name for path in candidates}
        assert result.status.available is True
        assert result.status.failed_batches == 0
        assert result.partial is False

    def test_progress_is_cumulative(self, tmp_path: Path) -> None:
        candidates = [tmp_path / f"p{index}.jpg" for index in range(5)]
        client = FakeClient(batch_size=2)
        progress: list[tuple[int, int]] = []
        read_exif_metadata(
            tmp_path,
            candidates,
            _fake_client(client),
            max_workers=1,
            on_batch_done=lambda done, total: progress.append((done, total)),
        )
        assert progress == [(2, 5), (4, 5), (5, 5)]

    def test_source_file_association_ignores_payload_order(self, tmp_path: Path) -> None:
        candidates = [tmp_path / "a.jpg", tmp_path / "b.jpg"]

        def reversed_payload(batch):
            return [
                {"SourceFile": str(path), "Make": f"make-{path.stem}"}
                for path in reversed(batch)
            ]

        client = FakeClient(batch_size=10, payload_for=reversed_payload)
        result = read_exif_metadata(tmp_path, candidates, _fake_client(client), max_workers=1)

        assert result.data["a.jpg"].make == "make-a"
        assert result.data["b.jpg"].make == "make-b"

    def test_missing_exiftool_entry_marks_file_failed(self, tmp_path: Path) -> None:
        candidates = [tmp_path / "a.jpg", tmp_path / "b.jpg"]
        client = FakeClient(
            batch_size=10,
            payload_for=lambda batch: [{"SourceFile": str(batch[0]), "Make": "Canon"}],
        )
        result = read_exif_metadata(tmp_path, candidates, _fake_client(client), max_workers=1)
        assert set(result.data) == {"a.jpg"}
        assert result.status.failed_batches == 1
        assert result.status.affected_files == ("b.jpg",)
        assert "incomplète" in (result.status.cause or "")

    def test_non_dict_payload_entries_mark_batch_incomplete(self, tmp_path: Path) -> None:
        candidates = [tmp_path / "a.jpg"]
        client = FakeClient(
            batch_size=10,
            payload_for=lambda batch: ["bruit", {"Make": "sans source"}],
        )
        result = read_exif_metadata(tmp_path, candidates, _fake_client(client), max_workers=1)
        assert result.data == {}
        assert result.status.failed_batches == 1
        assert result.status.affected_files == ("a.jpg",)
        assert "incomplète" in (result.status.cause or "")

    def test_source_file_error_is_isolated_and_marks_file_failed(self, tmp_path: Path) -> None:
        candidates = [tmp_path / "good.jpg", tmp_path / "bad.jpg", tmp_path / "other.jpg"]

        def payload(batch):
            return [
                {"SourceFile": str(batch[0]), "Make": "Canon", "Model": "R5"},
                {"SourceFile": str(batch[1]), "Error": "File is empty"},
                {"SourceFile": str(batch[2]), "Make": "Nikon"},
            ]

        client = FakeClient(batch_size=10, payload_for=payload)
        result = read_exif_metadata(tmp_path, candidates, _fake_client(client), max_workers=1)

        assert set(result.data) == {"good.jpg", "other.jpg"}
        assert result.data["good.jpg"].make == "Canon"
        assert "bad.jpg" not in result.data
        assert result.status.failed_batches == 1
        assert result.status.affected_files == ("bad.jpg",)
        assert "File is empty" in (result.status.cause or "")

    def test_missing_and_error_source_files_are_both_reported(self, tmp_path: Path) -> None:
        candidates = [tmp_path / "good.jpg", tmp_path / "bad.jpg", tmp_path / "omitted.jpg"]

        def payload(batch):
            return [
                {"SourceFile": str(batch[0]), "Make": "Canon"},
                {"SourceFile": str(batch[1]), "Error": "Cannot open file"},
            ]

        client = FakeClient(batch_size=10, payload_for=payload)
        result = read_exif_metadata(tmp_path, candidates, _fake_client(client), max_workers=1)

        assert set(result.data) == {"good.jpg"}
        assert result.status.failed_batches == 1
        assert result.status.affected_files == ("bad.jpg", "omitted.jpg")
        cause = result.status.cause or ""
        assert "SourceFile" in cause
        assert "Cannot open file" in cause

    def test_timeout_marks_batch_files_and_continues(self, tmp_path: Path) -> None:
        candidates = [tmp_path / f"p{index}.jpg" for index in range(4)]

        def payload(batch):
            if batch[0].name == "p0.jpg":
                raise ExifToolTimeoutError("timeout")
            return [{"SourceFile": str(path), "Make": "Canon"} for path in batch]

        client = FakeClient(batch_size=2, payload_for=payload)
        result = read_exif_metadata(tmp_path, candidates, _fake_client(client), max_workers=1)

        assert set(result.data) == {"p2.jpg", "p3.jpg"}
        assert result.status.failed_batches == 1
        assert result.status.affected_files == ("p0.jpg", "p1.jpg")
        assert result.status.cause == "timeout après relance (exiftool_timeout)"

    def test_generic_error_marks_batch_and_continues(self, tmp_path: Path) -> None:
        candidates = [tmp_path / f"p{index}.jpg" for index in range(4)]

        def payload(batch):
            if batch[0].name == "p0.jpg":
                raise ExifToolError("disque plein")
            return [{"SourceFile": str(path), "Make": "Canon"} for path in batch]

        client = FakeClient(batch_size=2, payload_for=payload)
        result = read_exif_metadata(tmp_path, candidates, _fake_client(client), max_workers=1)

        assert set(result.data) == {"p2.jpg", "p3.jpg"}
        assert result.status.failed_batches == 1
        assert result.status.cause == "erreur d'exécution : disque plein"

    def test_cancellation_between_batches_keeps_finished_data(self, tmp_path: Path) -> None:
        candidates = [tmp_path / f"p{index}.jpg" for index in range(4)]
        client = FakeClient(batch_size=2)
        checks: list[int] = []

        def cancel_check() -> bool:
            checks.append(1)
            return len(checks) > 2

        result = read_exif_metadata(
            tmp_path, candidates, _fake_client(client), cancel_check=cancel_check, max_workers=1
        )

        assert result.partial is True
        assert set(result.data) == {"p0.jpg", "p1.jpg"}
        assert client.calls == [["p0.jpg", "p1.jpg"]]

    def test_empty_candidate_list_is_supported(self, tmp_path: Path) -> None:
        client = FakeClient()
        result = read_exif_metadata(tmp_path, [], _fake_client(client))
        assert result.data == {}
        assert result.status.available is True
        assert client.calls == []


# ---------------------------------------------------------------------------
# Chemin pool -stay_open, sauvetage des lots et annulation rapide
# ---------------------------------------------------------------------------


class TestPoolReadExifMetadata:
    def test_poison_file_is_isolated_and_19_healthy_files_survive(
        self, tmp_path: Path, fake_exiftool_client
    ) -> None:
        from core.exceptions import ExifToolTimeoutError

        names = [f"p{i:02d}.jpg" for i in range(20)]
        candidates = [tmp_path / name for name in names]

        def read_handler(paths, _args):
            if any(p.name == "p07.jpg" for p in paths):
                raise ExifToolTimeoutError("fichier empoisonné")
            return [
                {
                    "SourceFile": str(p),
                    "Make": "Canon",
                    "Model": p.stem,
                    "FileType": "JPEG",
                    "ImageWidth": 4000,
                    "ImageHeight": 3000,
                }
                for p in paths
            ]

        fake_exiftool_client.read_handler = read_handler
        result = read_exif_metadata(
            tmp_path,
            candidates,
            fake_exiftool_client,
            max_workers=4,
            use_stay_open_pool=True,
            chunk_size=10,
            stay_open_timeout_seconds=5.0,
            rescue_on_failure=True,
        )

        assert result.partial is False
        assert len(result.data) == 19
        assert "p07.jpg" not in result.data
        assert result.data["p08.jpg"].model == "p08"
        assert result.status.affected_files == ("p07.jpg",)
        assert result.status.failed_batches == 1
        assert "timeout" in (result.status.cause or "")

    def test_multiple_poison_files_scattered_across_chunks_only_fail_alone(
        self, tmp_path: Path, fake_exiftool_client
    ) -> None:
        from core.exceptions import ExifToolTimeoutError

        poison = {"c03.jpg", "c11.jpg", "c29.jpg"}
        names = [f"c{i:02d}.jpg" for i in range(40)]
        candidates = [tmp_path / name for name in names]

        def read_handler(paths, _args):
            if any(p.name in poison for p in paths):
                raise ExifToolTimeoutError("poison")
            return [{"SourceFile": str(p), "Make": "Nikon"} for p in paths]

        fake_exiftool_client.read_handler = read_handler
        result = read_exif_metadata(
            tmp_path,
            candidates,
            fake_exiftool_client,
            max_workers=4,
            use_stay_open_pool=True,
            chunk_size=10,
            stay_open_timeout_seconds=5.0,
            rescue_on_failure=True,
        )

        assert len(result.data) == 37
        assert result.status.affected_files == ("c03.jpg", "c11.jpg", "c29.jpg")

    def test_omitted_source_file_is_recovered_by_individual_retry(
        self, tmp_path: Path, fake_exiftool_client
    ) -> None:
        candidates = [tmp_path / f"r{i}.jpg" for i in range(5)]
        individual_seen = 0

        def read_handler(paths, _args):
            nonlocal individual_seen
            if len(paths) == 1 and paths[0].name == "r2.jpg":
                individual_seen += 1
            omitted = "r2.jpg" if len(paths) > 1 else None
            return [
                {"SourceFile": str(p), "Make": "Sony"}
                for p in paths
                if p.name != omitted
            ]

        fake_exiftool_client.read_handler = read_handler
        result = read_exif_metadata(
            tmp_path,
            candidates,
            fake_exiftool_client,
            max_workers=3,
            use_stay_open_pool=True,
            chunk_size=5,
            rescue_on_failure=True,
        )

        assert individual_seen == 1
        assert len(result.data) == 5
        assert result.status.failed_batches == 0
        assert result.status.affected_files == ()

    def test_group_rescue_does_not_reread_recovered_files_individually(
        self, tmp_path: Path, fake_exiftool_client
    ) -> None:
        from core.exceptions import ExifToolTimeoutError

        names = [f"g{i:02d}.jpg" for i in range(12)]
        candidates = [tmp_path / name for name in names]

        def read_handler(paths, _args):
            if len(paths) == 12:
                raise ExifToolTimeoutError("lot complet trop lent")
            return [{"SourceFile": str(p), "Make": "Canon"} for p in paths]

        fake_exiftool_client.read_handler = read_handler
        result = read_exif_metadata(
            tmp_path,
            candidates,
            fake_exiftool_client,
            max_workers=1,
            use_stay_open_pool=True,
            chunk_size=12,
            stay_open_timeout_seconds=5.0,
            rescue_on_failure=True,
        )

        assert len(result.data) == 12
        assert result.status.failed_batches == 0
        assert result.status.affected_files == ()
        individual_calls = [
            paths
            for paths, _args in fake_exiftool_client.read_calls
            if len(paths) == 1
        ]
        assert individual_calls == []

    def test_explicit_exiftool_error_is_not_retried(
        self, tmp_path: Path, fake_exiftool_client
    ) -> None:
        candidates = [tmp_path / "good.jpg", tmp_path / "bad.jpg"]

        def read_handler(paths, _args):
            out = []
            for p in paths:
                if p.name == "bad.jpg":
                    out.append({"SourceFile": str(p), "Error": "File is empty"})
                else:
                    out.append({"SourceFile": str(p), "Make": "Canon"})
            return out

        fake_exiftool_client.read_handler = read_handler
        result = read_exif_metadata(
            tmp_path,
            candidates,
            fake_exiftool_client,
            max_workers=2,
            use_stay_open_pool=True,
            chunk_size=2,
            rescue_on_failure=True,
        )

        assert set(result.data) == {"good.jpg"}
        assert result.status.affected_files == ("bad.jpg",)
        assert "File is empty" in (result.status.cause or "")
        calls_with_bad = [
            paths
            for paths, _args in fake_exiftool_client.read_calls
            if any(p.name == "bad.jpg" for p in paths)
        ]
        assert len(calls_with_bad) == 1

    def test_pool_matches_classic_data_and_cumulative_progress(
        self, tmp_path: Path, fake_exiftool_client
    ) -> None:
        candidates = [tmp_path / f"m{i:02d}.jpg" for i in range(23)]
        fake_exiftool_client.metadata_by_name = {
            f"m{i:02d}.jpg": {"Make": "Canon", "Model": f"M{i}", "ISO": 100 + i}
            for i in range(23)
        }
        progress: list[tuple[int, int]] = []
        result_pool = read_exif_metadata(
            tmp_path,
            candidates,
            fake_exiftool_client,
            max_workers=4,
            on_batch_done=lambda d, t: progress.append((d, t)),
            use_stay_open_pool=True,
            chunk_size=6,
            rescue_on_failure=True,
        )
        result_classic = read_exif_metadata(
            tmp_path,
            candidates,
            fake_exiftool_client,
            max_workers=2,
            use_stay_open_pool=False,
            rescue_on_failure=False,
        )
        assert result_pool.data == result_classic.data
        assert progress[-1] == (23, 23)
        assert all(
            progress[i][0] <= progress[i + 1][0] for i in range(len(progress) - 1)
        )

    def test_pool_progress_is_emitted_as_chunks_finish_not_at_end(
        self, tmp_path: Path
    ) -> None:
        """Régression : on_batch_done doit avancer pendant la lecture, pas à la fin."""
        import threading

        release_others = threading.Event()
        first_chunk_finished = threading.Event()
        progress_calls: list[tuple[int, int, int]] = []
        completed_chunks = 0

        def read_handler(paths, _args):
            nonlocal completed_chunks
            is_first = paths[0].name == "p00.jpg"
            if is_first:
                completed_chunks += 1
            else:
                release_others.wait(timeout=5.0)
                completed_chunks += 1
            return [{"SourceFile": str(p), "Make": "Canon"} for p in paths]

        class _Client:
            available = True
            batch_size = 4

            def stay_open(self, timeout_seconds=None):
                # Mini session factice exécutant read_handler via le contrat JSON
                import json as _json

                from readers.exiftool_client import StayOpenResult as _SOR

                class _S:
                    is_running = True

                    def start(self):
                        pass

                    def stop(self):
                        pass

                    def execute(self, args, cancel_check=None):
                        tail = args[args.index("-n") + 1 :]
                        paths = [tmp_path / a for a in tail if not a.startswith("-")]
                        payload = read_handler(paths, ())
                        return _SOR(output=_json.dumps(payload), stderr="")

                return _S()

        candidates = [tmp_path / f"p{i:02d}.jpg" for i in range(20)]  # 5 lots de 4

        def on_done(done: int, total: int) -> None:
            progress_calls.append((done, total, completed_chunks))
            if done > 0 and completed_chunks >= 1:
                first_chunk_finished.set()
                release_others.set()  # libère les autres lots dès la 1re notification

        result = read_exif_metadata(
            tmp_path,
            candidates,
            _Client(),  # type: ignore[arg-type]
            max_workers=2,
            on_batch_done=on_done,
            use_stay_open_pool=True,
            chunk_size=4,
        )

        assert result.partial is False
        assert len(result.data) == 20
        assert len(progress_calls) == 5
        # Le tout premier appel de progression a lieu alors qu'un seul lot est terminé.
        assert progress_calls[0] == (4, 20, 1)
        assert [p[0] for p in progress_calls] == [4, 8, 12, 16, 20]

    def test_cancellation_is_prompt_when_pool_commands_are_slow(
        self, tmp_path: Path
    ) -> None:
        import json
        import threading
        import time

        from readers.exiftool_client import StayOpenResult

        cancel_event = threading.Event()
        timer = threading.Timer(0.05, cancel_event.set)
        timer.start()

        class _SlowSession:
            is_running = True

            def start(self) -> None:
                pass

            def stop(self) -> None:
                pass

            def execute(self, args, cancel_check=None):
                time.sleep(0.4)
                paths = [a for a in args[4:] if not a.startswith("-")]
                payload = [{"SourceFile": p, "Make": "Canon"} for p in paths]
                return StayOpenResult(output=json.dumps(payload), stderr="")

        class _SlowClient:
            available = True
            batch_size = 2

            def stay_open(self, timeout_seconds=None):
                return _SlowSession()

        candidates = [tmp_path / f"s{i}.jpg" for i in range(40)]
        t0 = time.monotonic()
        try:
            result = read_exif_metadata(
                tmp_path,
                candidates,
                _SlowClient(),  # type: ignore[arg-type]
                cancel_check=cancel_event.is_set,
                max_workers=2,
                use_stay_open_pool=True,
                chunk_size=2,
            )
        finally:
            timer.cancel()
        elapsed = time.monotonic() - t0
        assert result.partial is True
        assert elapsed < 3.0  # bien plus rapide que 20 lots × 0,4 s = 8 s


def test_parse_exif_datetime_differential_against_strptime() -> None:
    import random

    from readers.exiftool_reader import parse_exif_datetime

    def reference(raw: object) -> datetime | None:
        if raw is None or isinstance(raw, bool):
            return None
        text = str(raw).strip()
        if not text or text.startswith("0000"):
            return None
        for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue
        return None

    rng = random.Random(20260101)
    samples: list[object] = [
        None,
        True,
        False,
        "",
        "   ",
        "2024:02:29 12:00:00",
        "2023:02:29 12:00:00",
        "2024:1:2 3:4:5",
        "2024-1-2 3:4:5",
        "0000:01:01 00:00:00",
        "0001:01:01 00:00:00",
        "2024:12:31 23:59:60",
        "2024:12:31 24:00:00",
        "٢٠٢٤:٠١:٠١ ٠٠:٠٠:٠٠",
        "2024:01:01T00:00:00",
        2024,
        12.5,
    ]
    for _ in range(800):
        y = rng.choice([0, 1, 999, 1999, 2024, 9999])
        mo = rng.randint(0, 14)
        d = rng.randint(0, 33)
        h = rng.randint(0, 25)
        mi = rng.randint(0, 61)
        s = rng.randint(0, 61)
        sep = rng.choice([":", "-"])
        pad = rng.choice([True, False])
        fmt_y = f"{y:04d}" if pad else str(y)
        body = (
            f"{fmt_y}{sep}{mo:02d}{sep}{d:02d} {h:02d}:{mi:02d}:{s:02d}"
            if pad
            else f"{fmt_y}{sep}{mo}{sep}{d} {h}:{mi}:{s}"
        )
        samples.append(rng.choice(["", " ", "  "]) + body + rng.choice(["", " ", "x"]))

    for raw in samples:
        assert parse_exif_datetime(raw) == reference(raw), repr(raw)
