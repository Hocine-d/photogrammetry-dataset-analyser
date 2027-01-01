"""Tests de sérialisation JSON v1 des rapports (``core/report_serialization.py``).

Couvre :
- schéma racine v1, exclusion de ``default_dataset_name``, ``export_options``,
  compteurs ``summary`` et compatibilité ``json.dumps(..., allow_nan=False)`` ;
- confidentialité GPS par défaut (``include_gps=False`` -> ``"gps": null`` mais
  ``"gps_state"`` conservé ; coordonnées exposées uniquement si ``include_gps=True``) ;
- ``default_statuses`` (``unusable`` vs ``to_review``) et repli d'un mapping partiel ;
- exhaustivité sans troncature ni filtrage par vue (toutes photos, tous signalements,
  tous ``affected_files``, tous ``ignored_files``), index ``findings`` par photo ;
- fidélité des dates (naïve sans fuseau inventé vs offset-aware vs ``None``) ;
- conversion des types complexes dans ``details`` (``MappingProxyType``, ``Path``,
  ``Enum``, ``datetime``) et rapports partiels.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType

from core.models import GpsState, Orientation, ReadResult, Scope, Severity
from core.read_mode import ReadCheckDecision
from core.report_serialization import (
    REPORT_SCHEMA_VERSION,
    default_statuses,
    finding_to_json,
    photo_to_json,
    report_to_json,
)
from tests.factories import make_finding, make_gps, make_photo, make_report


def test_report_to_json_schema_v1_and_strict_json_serializable() -> None:
    p1 = make_photo(
        "a.jpg",
        size_bytes=1234,
        camera_make="Sony",
        camera_model="ILCE-7RM4",
        lens_model="FE 24mm",
        focal_length_mm=24.0,
        focal_length_35mm=24.0,
        aperture_f=8.0,
        iso=100,
        exposure_time_s=0.004,
        datetime_original=datetime(2026, 5, 1, 14, 0, 0),
        subsec="25",
        orientation_tag=1,
        white_balance="Auto",
        flash_fired=True,
        integrity_fingerprint="fp-a",
        quick_hash="qh-a",
        sha256_full="sha-a",
        exif_warnings=("minor tag",),
    )
    p2 = make_photo(
        "bad.jpg",
        read_result=ReadResult.UNREADABLE,
        read_error="tronqué",
        format=None,
        width_raw=None,
        height_raw=None,
        width_effective=None,
        height_effective=None,
        orientation=None,
    )
    f_photo = make_finding(
        "exif_warning",
        Severity.ATTENTION,
        ("a.jpg",),
        scope=Scope.PHOTO,
        recommendation="Vérifier",
    )
    f_crit = make_finding(
        "unreadable_file",
        Severity.PROBLEMATIQUE,
        ("bad.jpg",),
        scope=Scope.PHOTO,
    )
    f_profile = make_finding(
        "multi_camera",
        Severity.INFORMATION,
        ("a.jpg",),
        scope=Scope.DATASET,
    )
    report = make_report(
        source_path=Path("C:/datasets/site"),
        default_dataset_name="nom_interne_non_exporte",
        photos=(p1, p2),
        findings=(f_photo, f_crit, f_profile),
        ignored_files=("notes.txt", "readme.md"),
    )

    payload = report_to_json(report)

    assert payload["schema_version"] == REPORT_SCHEMA_VERSION == 1
    assert "default_dataset_name" not in payload
    assert set(payload.keys()) == {
        "schema_version",
        "generated_at",
        "app_version",
        "analysis_config",
        "read_check",
        "export_options",
        "source_path",
        "is_partial",
        "summary",
        "findings",
        "photos",
        "ignored_files",
    }
    assert payload["read_check"] is None
    assert payload["export_options"] == {
        "include_gps": False,
        "include_inventory_csv": True,
    }
    assert payload["summary"] == {
        "total_files_detected": 4,
        "images_supported": 2,
        "non_image_files_ignored": 2,
        "unreadable_files": 1,
        "total_volume_bytes": 1244,
        "findings_by_severity": {
            "information": 1,
            "attention": 1,
            "avertissement": 0,
            "problematique": 1,
        },
    }
    assert payload["ignored_files"] == ["notes.txt", "readme.md"]

    first_photo = payload["photos"][0]
    assert first_photo["camera"] == {
        "make": "Sony",
        "model": "ILCE-7RM4",
        "lens_model": "FE 24mm",
    }
    assert first_photo["focal_length_mm"] == 24.0
    assert first_photo["aperture_f"] == 8.0
    assert first_photo["iso"] == 100
    assert first_photo["exposure_time_s"] == 0.004
    assert first_photo["subsec"] == "25"
    assert first_photo["orientation_tag"] == 1
    assert first_photo["white_balance"] == "Auto"
    assert first_photo["flash_fired"] is True
    assert first_photo["exif_warnings"] == ["minor tag"]
    assert first_photo["integrity_fingerprint"] == "fp-a"
    assert first_photo["quick_hash"] == "qh-a"
    assert first_photo["sha256_full"] == "sha-a"
    assert first_photo["status"] == "to_review"
    assert first_photo["findings"] == ["exif_warning", "multi_camera"]
    assert payload["photos"][1]["flash_fired"] is None

    # Doit se sérialiser strictement sans NaN/Infinity ni objets non natifs
    raw_json = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    assert "nom_interne_non_exporte" not in raw_json


def test_flash_fired_serializes_true_false_and_none() -> None:
    photos = (
        make_photo("fired.jpg", flash_fired=True),
        make_photo("not_fired.jpg", flash_fired=False),
        make_photo("unknown.jpg", flash_fired=None),
    )
    payload = report_to_json(make_report(photos=photos))
    values = {p["relative_path"]: p["flash_fired"] for p in payload["photos"]}
    assert values == {
        "fired.jpg": True,
        "not_fired.jpg": False,
        "unknown.jpg": None,
    }
    raw_json = json.dumps(payload, allow_nan=False)
    assert '"flash_fired": true' in raw_json
    assert '"flash_fired": false' in raw_json
    assert '"flash_fired": null' in raw_json


def test_gps_excluded_by_default_and_included_only_when_explicitly_requested() -> None:
    p_gps = make_photo(
        "geo.jpg",
        gps=make_gps(latitude=48.856612, longitude=2.352219, altitude_m=123.4),
        gps_state=GpsState.OK,
    )
    p_no_gps = make_photo("nogeo.jpg", gps=None, gps_state=GpsState.ABSENT)
    report = make_report(photos=(p_gps, p_no_gps))

    # Défaut : GPS exclus (confidentialité)
    safe_payload = report_to_json(report)
    safe_text = json.dumps(safe_payload, allow_nan=False)
    assert "48.856612" not in safe_text
    assert "2.352219" not in safe_text
    assert "123.4" not in safe_text

    by_name_safe = {p["relative_path"]: p for p in safe_payload["photos"]}
    assert by_name_safe["geo.jpg"]["gps"] is None
    assert by_name_safe["geo.jpg"]["gps_state"] == "ok"
    assert by_name_safe["nogeo.jpg"]["gps"] is None

    # Opt-in include_gps=True
    with_gps = report_to_json(report, include_gps=True, include_inventory_csv=False)
    assert with_gps["export_options"] == {
        "include_gps": True,
        "include_inventory_csv": False,
    }
    by_name_gps = {p["relative_path"]: p for p in with_gps["photos"]}
    assert by_name_gps["geo.jpg"]["gps"] == {
        "latitude": 48.856612,
        "longitude": 2.352219,
        "altitude_m": 123.4,
    }
    assert by_name_gps["nogeo.jpg"]["gps"] is None


def test_default_statuses_and_custom_mapping_fallback() -> None:
    photos = (
        make_photo("a.jpg", read_result=ReadResult.OK),
        make_photo("raw.cr3", read_result=ReadResult.METADATA_ONLY),
        make_photo("bad.jpg", read_result=ReadResult.UNREADABLE),
    )
    report = make_report(photos=photos)

    defaults = default_statuses(report)
    assert defaults == {
        "a.jpg": "to_review",
        "raw.cr3": "to_review",
        "bad.jpg": "unusable",
    }

    # Mapping personnalisé partiel : les photos omises retombent sur "to_review".
    payload = report_to_json(report, statuses={"a.jpg": "kept"})
    by_name = {p["relative_path"]: p["status"] for p in payload["photos"]}
    assert by_name == {
        "a.jpg": "kept",
        "raw.cr3": "to_review",
        "bad.jpg": "to_review",
    }


def test_datetimes_preserve_naive_vs_offset_without_inventing_timezone() -> None:
    naive_dt = datetime(2026, 7, 15, 9, 5, 1)
    aware_dt = datetime(2026, 7, 15, 9, 5, 1, tzinfo=timezone(timedelta(hours=2)))

    p_naive = make_photo("naive.jpg", datetime_original=naive_dt)
    p_aware = make_photo("aware.jpg", datetime_original=aware_dt)
    p_none = make_photo("none.jpg", datetime_original=None)

    assert photo_to_json(p_naive, "kept", (), False)["datetime_original"] == "2026-07-15T09:05:01"
    assert (
        photo_to_json(p_aware, "kept", (), False)["datetime_original"]
        == "2026-07-15T09:05:01+02:00"
    )
    assert photo_to_json(p_none, "kept", (), False)["datetime_original"] is None


def test_no_truncation_all_affected_files_and_finding_details_to_plain() -> None:
    many_names = tuple(f"p_{i:04d}.jpg" for i in range(1200))
    photos = tuple(make_photo(name) for name in many_names)
    big_finding = make_finding(
        "duplicate_exact",
        Severity.AVERTISSEMENT,
        affected=many_names,
        scope=Scope.DATASET,
        details=MappingProxyType(
            {
                "files": many_names,
                "root": Path("dataset"),
                "severity": Severity.AVERTISSEMENT,
                "when": datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
            }
        ),
        recommendation="Vérifier",
    )
    profile_finding = make_finding(
        "camera_summary",
        Severity.INFORMATION,
        affected=("p_0000.jpg",),
        scope=Scope.DATASET,
    )
    report = make_report(photos=photos, findings=(big_finding, profile_finding))
    payload = report_to_json(report)

    assert len(payload["photos"]) == 1200
    assert len(payload["findings"]) == 2
    assert len(payload["findings"][0]["affected_files"]) == 1200

    # Index findings par photo inclut tous les constats qui citent la photo (y compris profil/lot)
    by_name = {p["relative_path"]: p for p in payload["photos"]}
    assert by_name["p_0000.jpg"]["findings"] == ["duplicate_exact", "camera_summary"]
    assert by_name["p_1199.jpg"]["findings"] == ["duplicate_exact"]

    f_json = finding_to_json(big_finding)
    assert isinstance(f_json["details"]["files"], list)
    assert f_json["details"]["root"] == "dataset"
    assert f_json["details"]["severity"] == "avertissement"
    assert f_json["details"]["when"] == "2026-01-02T03:04:05+00:00"


def test_partial_report_serialization() -> None:
    report = make_report(
        photos=(make_photo("a.jpg"),),
        findings=(),
        is_partial=True,
    )
    payload = report_to_json(report)
    assert payload["is_partial"] is True
    assert payload["findings"] == []
    assert payload["summary"]["findings_by_severity"] == {
        "information": 0,
        "attention": 0,
        "avertissement": 0,
        "problematique": 0,
    }
    assert payload["photos"][0]["orientation"] == Orientation.LANDSCAPE.value


def test_read_check_decision_is_serialized_with_seven_exact_keys() -> None:
    decision = ReadCheckDecision(
        configured="auto",
        effective="header",
        reason="auto_cost_above_budget",
        pixel_file_count=350,
        unknown_dimensions_count=4,
        estimated_full_seconds=35.012345,
        budget_seconds=30.0,
    )
    report = make_report(photos=(make_photo("a.jpg"),), read_check=decision)

    for include_gps in (False, True):
        payload = report_to_json(report, include_gps=include_gps)
        assert payload["schema_version"] == REPORT_SCHEMA_VERSION == 1
        assert payload["analysis_config"]["analysis"]["read_check_mode"] == "auto"
        assert payload["read_check"] == {
            "configured": "auto",
            "effective": "header",
            "reason": "auto_cost_above_budget",
            "pixel_file_count": 350,
            "unknown_dimensions_count": 4,
            "estimated_full_seconds": 35.012,
            "budget_seconds": 30.0,
        }
        assert set(payload["read_check"]) == {
            "configured",
            "effective",
            "reason",
            "pixel_file_count",
            "unknown_dimensions_count",
            "estimated_full_seconds",
            "budget_seconds",
        }
        serialized = json.dumps(payload, allow_nan=False)
        assert json.loads(serialized)["read_check"]["budget_seconds"] == 30.0
        text = json.dumps(payload["read_check"])
        assert "a.jpg" not in text
        assert "latitude" not in text and "longitude" not in text