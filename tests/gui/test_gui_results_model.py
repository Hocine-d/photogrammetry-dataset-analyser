"""Tests Qt du modèle et du proxy de résultats (``gui/results_view.py``).

Couvre ``TestHelpers`` (helpers d'état et de rôle), ``PhotoTableModel``
(colonnes, statuts, signalements, gel) et ``PhotoFilterProxy`` (filtres,
tri, chemins masqués et verrouillage des rejets).
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PySide6.QtCore import QModelIndex, Qt

import gui.results_view as results_view_mod
from core.models import (
    ORIENTATION_LABELS,
    SEVERITY_LABELS,
    GpsData,
    GpsState,
    Orientation,
    PhotoStatus,
    Severity,
)
from gui.results_view import (
    COLUMNS,
    STATUS_GROUP_LABELS,
    PhotoFilterProxy,
    PhotoTableModel,
    SEVERITY_LABELS_inverse,
    TableColumn,
    _is_checked,
    _role_value,
    display_status_label,
)
from rules.profile import group_key
from tests.factories import make_finding, make_photo, make_report
from tests.gui.results_view_helpers import (
    broken,
    column_position,
    photo_a,
    photo_b,
)


class TestHelpers:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (None, False),
            (False, False),
            (True, True),
            (0, False),
            (2, True),
            (Qt.Unchecked, False),
            (Qt.PartiallyChecked, False),
            (Qt.Checked, True),
            ("2", False),
        ],
    )
    def test_is_checked(self, value: Any, expected: bool) -> None:
        assert _is_checked(value) is expected

    def test_role_value(self) -> None:
        assert _role_value(42) == 42
        assert _role_value(Qt.DisplayRole) == 0
        assert _role_value(Qt.CheckStateRole) == Qt.CheckStateRole.value
        assert _role_value(object()) == -1

    @pytest.mark.parametrize(
        ("code", "label"),
        [
            ("kept", "Conservée"),
            ("to_review", "Conservée"),
            ("rejected", "Rejetée"),
            ("unusable", "Non exploitable"),
            ("inconnu", "inconnu"),
            ("", ""),
        ],
    )
    def test_display_status_label(self, code: str, label: str) -> None:
        assert display_status_label(code) == label

    def test_status_and_severity_mappings(self) -> None:
        assert STATUS_GROUP_LABELS == {
            "conserved": "Conservée",
            "rejected": "Rejetée",
            "unusable": "Non exploitable",
        }
        for code, label in SEVERITY_LABELS.items():
            assert SEVERITY_LABELS_inverse(label) == code
        assert SEVERITY_LABELS_inverse("Inconnu") == "Inconnu"


class TestPhotoTableModel:
    def build(self) -> PhotoTableModel:
        model = PhotoTableModel()
        findings = (
            make_finding(
                "iso_high", Severity.ATTENTION, ("a.jpg",), message="ISO élevé"
            ),
        )
        model.set_report(
            make_report(
                photos=(photo_a(), photo_b(), broken()),
                findings=findings,
            )
        )
        return model

    def test_columns_and_accessors(self) -> None:
        model = self.build()
        reject_column = column_position(model, "reject")
        assert model.rowCount() == 3
        assert model.rowCount(model.row_index(0)) == 0
        assert model.columnCount() == len(COLUMNS)
        assert model.paths() == ["a.jpg", "b.jpg", "broken.jpg"]
        assert model.row_of("b.jpg") == 1
        assert model.row_of("absent") is None
        record = model.record(0)
        assert record is not None
        assert record.relative_path == "a.jpg"
        assert model.record(-1) is None
        assert model.record(99) is None
        assert model.relative_path(99) is None
        assert model.records[0].relative_path == "a.jpg"
        assert model.headerData(reject_column, Qt.Horizontal, Qt.DisplayRole) == "Rejeter"
        assert model.headerData(reject_column, Qt.Horizontal, Qt.TextAlignmentRole) == Qt.AlignCenter
        assert model.headerData(reject_column, Qt.Vertical, Qt.DisplayRole) is None
        assert model.headerData(len(COLUMNS), Qt.Horizontal, Qt.DisplayRole) is None

    def test_visible_column_order_and_labels_contract(self) -> None:
        model = PhotoTableModel()
        assert [column.label for column in COLUMNS] == [
            "Rejeter", "Fichier", "Date et heure", "Dimensions", "Orientation",
            "Appareil", "Focale", "Ouverture", "ISO", "Vitesse", "GPS", "Format",
            "Statut", "Niveau",
        ]
        assert len({column.key for column in COLUMNS}) == len(COLUMNS)
        assert [
            model.headerData(section, Qt.Horizontal, Qt.DisplayRole)
            for section in range(model.columnCount())
        ] == [column.label for column in COLUMNS]

    def test_default_statuses(self) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(), broken())))
        assert model.status_code("a.jpg") == PhotoStatus.TO_REVIEW.value
        assert model.status_code("broken.jpg") == PhotoStatus.UNUSABLE.value
        assert model.status_code("absent") == PhotoStatus.TO_REVIEW.value

    def test_set_report_excludes_profile_and_picks_most_severe(self) -> None:
        model = PhotoTableModel()
        findings = (
            make_finding("iso_high", Severity.ATTENTION, ("a.jpg",)),
            make_finding("unreadable_file", Severity.PROBLEMATIQUE, ("a.jpg", "broken.jpg")),
            make_finding("multi_camera", Severity.AVERTISSEMENT, ("a.jpg",)),
        )
        model.set_report(make_report(photos=(photo_a(), broken()), findings=findings))

        assert "multi_camera" not in model.findings_for_path("a.jpg")
        assert set(model.findings_for_path("a.jpg")) == {"iso_high", "unreadable_file"}
        assert model.severity_for_path("a.jpg") == "problematique"
        severity_column = column_position(model, "severity")
        assert model.data(model.index(0, severity_column), Qt.DisplayRole) == "Problématique"

    def test_display_columns(self) -> None:
        aware_a = make_photo(
            "a.jpg",
            width_raw=4000,
            height_raw=3000,
            camera_make="Canon",
            camera_model="EOS R5",
            lens_model="RF24-105",
            focal_length_mm=35.0,
            aperture_f=2.8,
            iso=800,
            exposure_time_s=1 / 250,
            datetime_original=datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC),
            gps=GpsData(48.0, 2.0),
            gps_state=GpsState.OK,
        )
        model = PhotoTableModel()
        model.set_report(
            make_report(
                photos=(aware_a, broken()),
                findings=(make_finding("iso_high", Severity.ATTENTION, ("a.jpg",)),),
            )
        )
        expected_values = {
            "reject": "",
            "file": "a.jpg",
            "datetime": "2026-01-01 10:00:00",
            "dimensions": "4000×3000",
            "orientation": ORIENTATION_LABELS[Orientation.LANDSCAPE.value],
            "camera": "Canon EOS R5",
            "focal": "35 mm",
            "aperture": "f/2,8",
            "iso": "800",
            "shutter": "1/250\u00a0s",
            "gps": "Oui",
            "format": "JPEG",
            "status": "Conservée",
            "severity": "Attention",
        }
        values = {
            column.key: model.data(
                model.index(0, column_position(model, column.key)), Qt.DisplayRole
            )
            for column in COLUMNS
        }
        assert values == expected_values
        reject_column = column_position(model, "reject")
        index = model.index(0, reject_column)
        assert model.data(index, Qt.TextAlignmentRole) == Qt.AlignCenter
        assert model.data(index, Qt.UserRole) == "a.jpg"

        broken_values = [
            model.data(
                model.index(1, column_position(model, key)), Qt.DisplayRole
            )
            for key in (
                "datetime", "dimensions", "orientation", "camera", "focal",
                "aperture", "iso", "shutter", "format",
            )
        ]
        assert broken_values == ["—"] * 9
        assert model.data(
            model.index(1, column_position(model, "gps")), Qt.DisplayRole
        ) == "Non"
        assert model.data(
            model.index(1, column_position(model, "status")), Qt.DisplayRole
        ) == "Non exploitable"
        assert model.data(
            model.index(1, column_position(model, "severity")), Qt.DisplayRole
        ) == "—"

    def test_check_state_and_flags(self) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(), broken())))
        reject_column = column_position(model, "reject")
        file_column = column_position(model, "file")

        assert model.flags(model.index(0, reject_column)) & Qt.ItemIsUserCheckable
        assert not (
            model.flags(model.index(0, file_column)) & Qt.ItemIsUserCheckable
        )
        assert not (
            model.flags(model.index(1, reject_column)) & Qt.ItemIsUserCheckable
        )
        assert model.data(model.index(0, reject_column), Qt.CheckStateRole) == Qt.Unchecked
        assert model.data(model.index(1, reject_column), Qt.CheckStateRole) is None
        assert model.flags(QModelIndex()) == Qt.NoItemFlags

    def test_set_data_toggles_rejection(self) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(), broken())))
        toggles: list[tuple[str, bool]] = []
        model.rejectionToggled.connect(
            lambda path, rejected: toggles.append((path, rejected))
        )
        index = model.index(0, column_position(model, "reject"))

        assert model.setData(index, Qt.Checked, Qt.CheckStateRole) is True
        assert model.status_code("a.jpg") == PhotoStatus.REJECTED.value
        assert model.data(index, Qt.CheckStateRole) == Qt.Checked
        assert toggles == [("a.jpg", True)]

        assert model.setData(index, Qt.Unchecked, Qt.CheckStateRole) is True
        assert model.status_code("a.jpg") == PhotoStatus.TO_REVIEW.value
        assert toggles[-1] == ("a.jpg", False)

        # Valeur identique : aucun changement, aucun signal.
        assert model.setData(index, Qt.Unchecked, Qt.CheckStateRole) is False
        assert toggles == [("a.jpg", True), ("a.jpg", False)]

    def test_set_data_refuses_locked_and_other_roles(self) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(), broken())))
        reject_column = column_position(model, "reject")
        file_column = column_position(model, "file")
        locked = model.index(1, reject_column)
        assert model.setData(locked, Qt.Checked, Qt.CheckStateRole) is False
        assert (
            model.setData(
                model.index(0, file_column), Qt.Checked, Qt.CheckStateRole
            )
            is False
        )
        assert (
            model.setData(
                model.index(0, reject_column), Qt.Checked, Qt.EditRole
            )
            is False
        )
        assert (
            model.setData(
                model.index(-1, reject_column), Qt.Checked, Qt.CheckStateRole
            )
            is False
        )

    def test_set_status_code_rules(self) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(), broken())))
        model.set_status_code("a.jpg", PhotoStatus.KEPT.value)
        assert model.status_code("a.jpg") == PhotoStatus.KEPT.value
        model.set_status_code("a.jpg", PhotoStatus.UNUSABLE.value)
        model.set_status_code("a.jpg", "inconnu")
        assert model.status_code("a.jpg") == PhotoStatus.KEPT.value
        model.set_status_code("absent", PhotoStatus.REJECTED.value)
        model.set_status_code("broken.jpg", PhotoStatus.REJECTED.value)
        assert model.status_code("broken.jpg") == PhotoStatus.UNUSABLE.value

    def test_set_status_codes_bulk_single_signal_and_ignores_invalid(self) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(), photo_b(), broken())))
        changed: list[tuple[int, int]] = []
        toggles: list[tuple[str, bool]] = []
        model.dataChanged.connect(lambda tl, br, _r=(): changed.append((tl.row(), br.row())))
        model.rejectionToggled.connect(lambda p, r: toggles.append((p, r)))

        # Un code invalide sur un chemin existant ("b.jpg") et UNUSABLE sont ignorés.
        model.set_status_codes(
            {
                "a.jpg": PhotoStatus.REJECTED.value,
                "b.jpg": "inconnu",
                "broken.jpg": PhotoStatus.REJECTED.value,
                "absent.jpg": PhotoStatus.REJECTED.value,
            }
        )
        assert model.status_code("a.jpg") == PhotoStatus.REJECTED.value
        assert model.status_code("b.jpg") == PhotoStatus.TO_REVIEW.value
        assert model.status_code("broken.jpg") == PhotoStatus.UNUSABLE.value
        assert changed == [(0, 0)]
        assert toggles == []

        changed.clear()
        model.set_status_codes(
            {
                "a.jpg": PhotoStatus.KEPT.value,
                "b.jpg": PhotoStatus.REJECTED.value,
            }
        )
        assert changed == [(0, 1)]

    def test_append_records_deduplicates(self) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(),)))
        added: list[tuple[int, int]] = []
        model.rowsInserted.connect(lambda _p, first, last: added.append((first, last)))

        model.append_records([photo_b(), broken(), broken()])
        model.append_records([photo_a(), photo_b(), broken()])

        assert model.paths() == ["a.jpg", "b.jpg", "broken.jpg"]
        assert added == [(1, 2)]
        model.append_records([])
        assert model.paths() == ["a.jpg", "b.jpg", "broken.jpg"]

    def test_set_findings_and_tooltip(self) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(), photo_b())))
        model.set_findings(
            {"a.jpg": ["iso_high"], "b.jpg": ["slow_shutter"]},
            {"iso_high": "problematique", "slow_shutter": "information"},
        )
        severity_column = column_position(model, "severity")
        file_column = column_position(model, "file")
        assert model.data(model.index(0, severity_column), Qt.DisplayRole) == "Problématique"
        assert model.data(model.index(1, severity_column), Qt.DisplayRole) == "Information"
        assert model.data(model.index(0, severity_column), Qt.ToolTipRole) == "iso_high"
        assert model.data(model.index(0, file_column), Qt.ToolTipRole) is None

    def test_unknown_severity_defaults_to_information(self) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(),)))
        model.set_findings({"a.jpg": ["custom_rule"]}, {"custom_rule": "hors_barème"})
        severity_column = column_position(model, "severity")
        assert model.data(model.index(0, severity_column), Qt.DisplayRole) == "Information"

    def test_clear(self) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(),)))
        model.clear()
        assert model.rowCount() == 0
        assert model.paths() == []
        assert model.row_of("a.jpg") is None
        assert model.data(model.row_index(0)) is None


class TestPhotoFilterProxy:
    def build(self) -> tuple[PhotoTableModel, PhotoFilterProxy]:
        model = PhotoTableModel()
        findings = (
            make_finding("iso_high", Severity.ATTENTION, ("a.jpg",)),
            make_finding("slow_shutter", Severity.PROBLEMATIQUE, ("b.jpg",)),
        )
        model.set_report(
            make_report(photos=(photo_a(), photo_b(), broken()), findings=findings)
        )
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)
        return model, proxy

    def paths(self, proxy: PhotoFilterProxy) -> list[str]:
        model = cast(PhotoTableModel, proxy.sourceModel())
        paths: list[str] = []
        for row in range(proxy.rowCount()):
            relative = model.relative_path(proxy.mapToSource(proxy.row_index(row)).row())
            assert relative is not None
            paths.append(relative)
        return paths

    def test_unknown_filter_raises(self) -> None:
        proxy = PhotoFilterProxy()
        with pytest.raises(KeyError, match="Filtre inconnu"):
            proxy.set_filter("typo", "x")

    def test_filter_invalidation_supports_qt_66(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _model, proxy = self.build()

        monkeypatch.setattr(proxy, "beginFilterChange", None, raising=False)
        monkeypatch.setattr(proxy, "endFilterChange", None, raising=False)

        proxy.set_filter("camera_filter", "Nikon Z7")
        assert self.paths(proxy) == ["b.jpg"]
        proxy.set_filter("camera_filter", "")
        assert len(self.paths(proxy)) == 3

    def test_rule_and_severity_filters(self) -> None:
        _model, proxy = self.build()
        proxy.set_filter("rule_filter", "iso_high")
        assert self.paths(proxy) == ["a.jpg"]
        proxy.set_filter("rule_filter", "")
        proxy.set_filter("severity_filter", "Problématique")
        assert self.paths(proxy) == ["b.jpg"]
        proxy.set_filter("severity_filter", "Attention")
        assert self.paths(proxy) == ["a.jpg"]
        proxy.set_filter("severity_filter", "problematique")
        assert self.paths(proxy) == ["b.jpg"]
        proxy.set_filter("severity_filter", "")
        assert len(self.paths(proxy)) == 3

    def test_camera_filter_ignores_case_and_extra_spaces(self) -> None:
        model = PhotoTableModel()
        model.set_report(
            make_report(
                photos=(
                    make_photo("a.jpg", camera_make="Canon", camera_model="EOS R5"),
                    make_photo("b.jpg", camera_make="CANON", camera_model="EOS R5"),
                    make_photo("c.jpg", camera_make="Nikon", camera_model="Z7"),
                )
            )
        )
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)
        proxy.set_filter("camera_filter", "  canon   eos r5 ")
        assert set(self.paths(proxy)) == {"a.jpg", "b.jpg"}
        proxy.set_filter("camera_filter", "")

    def test_attribute_filters(self) -> None:
        _model, proxy = self.build()
        proxy.set_filter("camera_filter", "Nikon Z7")
        assert self.paths(proxy) == ["b.jpg"]
        proxy.set_filter("camera_filter", "—")
        assert self.paths(proxy) == ["broken.jpg"]
        proxy.set_filter("camera_filter", "")
        proxy.set_filter("focal_filter", "50 mm")
        assert self.paths(proxy) == ["b.jpg"]
        proxy.set_filter("focal_filter", "")
        proxy.set_filter("orientation_filter", "Portrait")
        assert self.paths(proxy) == []
        proxy.set_filter("orientation_filter", "—")
        assert self.paths(proxy) == ["broken.jpg"]
        proxy.set_filter("orientation_filter", "")
        proxy.set_filter("gps_filter", "oui")
        assert self.paths(proxy) == ["a.jpg"]
        proxy.set_filter("gps_filter", "non")
        assert set(self.paths(proxy)) == {"b.jpg", "broken.jpg"}

    def test_status_filter_merges_kept_and_review(self) -> None:
        model, proxy = self.build()
        model.set_status_code("a.jpg", PhotoStatus.REJECTED.value)
        proxy.set_filter("status_filter", "rejected")
        assert self.paths(proxy) == ["a.jpg"]
        proxy.set_filter("status_filter", "unusable")
        assert self.paths(proxy) == ["broken.jpg"]
        proxy.set_filter("status_filter", "conserved")
        assert set(self.paths(proxy)) == {"b.jpg"}
        proxy.set_filter("status_filter", "")

    def test_search_filter_is_case_insensitive(self) -> None:
        _model, proxy = self.build()
        proxy.set_filter("search_filter", "B.J")
        assert self.paths(proxy) == ["b.jpg"]
        proxy.set_filter("search_filter", "")
        assert len(self.paths(proxy)) == 3

    def test_group_filter(self) -> None:
        model, proxy = self.build()
        record = model.record(0)
        assert record is not None
        proxy.set_filter(
            "group_filter", ("camera", group_key(record, "camera", 0.1))
        )
        assert self.paths(proxy) == ["a.jpg"]
        proxy.set_filter("group_filter", None)
        assert len(self.paths(proxy)) == 3

    def test_numeric_sorting_discriminates_from_text_and_handles_missing(self) -> None:
        model, proxy = self.build()
        model.clear()
        model.set_report(
            make_report(
                photos=(
                    make_photo("high.jpg", iso=1600, focal_length_mm=50.0, width_raw=2000, height_raw=3000),
                    make_photo("mid.jpg", iso=200, focal_length_mm=24.0, width_raw=6000, height_raw=4000),
                    make_photo("low.jpg", iso=100, focal_length_mm=None, width_raw=None, height_raw=None, orientation=None),
                )
            )
        )
        # Tri numérique : 100 < 200 < 1600 (en tri texte, "1600" précéderait "200").
        iso_column = column_position(model, "iso")
        proxy.sort(iso_column, Qt.AscendingOrder)
        assert self.paths(proxy) == ["low.jpg", "mid.jpg", "high.jpg"]
        proxy.sort(iso_column, Qt.DescendingOrder)
        assert self.paths(proxy) == ["high.jpg", "mid.jpg", "low.jpg"]

        # Colonne « Focale » : valeur absente (float("-inf")) en premier en croissant.
        proxy.sort(column_position(model, "focal"), Qt.AscendingOrder)
        assert self.paths(proxy) == ["low.jpg", "mid.jpg", "high.jpg"]

        # Colonne « Dimensions » : 0 (None) < 6M < 24M.
        proxy.sort(column_position(model, "dimensions"), Qt.DescendingOrder)
        assert self.paths(proxy) == ["mid.jpg", "high.jpg", "low.jpg"]

    def test_reject_column_sorts_by_rejection_state(self) -> None:
        model, proxy = self.build()
        model.clear()
        model.set_report(
            make_report(
                photos=(
                    make_photo("a.jpg"),
                    make_photo("b.jpg"),
                )
            )
        )
        model.set_status_code("a.jpg", PhotoStatus.REJECTED.value)

        reject_column = column_position(model, "reject")
        proxy.sort(reject_column, Qt.AscendingOrder)
        assert self.paths(proxy) == ["b.jpg", "a.jpg"]
        proxy.sort(reject_column, Qt.DescendingOrder)
        assert self.paths(proxy) == ["a.jpg", "b.jpg"]

    def test_severity_column_sorts_by_severity_order(self) -> None:
        model, proxy = self.build()
        model.clear()
        model.set_report(
            make_report(
                photos=(
                    make_photo("attention.jpg"),
                    make_photo("avertissement.jpg"),
                    make_photo("information.jpg"),
                    make_photo("problematique.jpg"),
                    make_photo("none.jpg"),
                )
            )
        )
        model.set_findings(
            {
                "attention.jpg": ["r_attention"],
                "avertissement.jpg": ["r_avertissement"],
                "information.jpg": ["r_information"],
                "problematique.jpg": ["r_problematique"],
            },
            {
                "r_attention": "attention",
                "r_avertissement": "avertissement",
                "r_information": "information",
                "r_problematique": "problematique",
            },
        )

        severity_column = column_position(model, "severity")
        proxy.sort(severity_column, Qt.AscendingOrder)
        assert self.paths(proxy) == [
            "problematique.jpg",
            "avertissement.jpg",
            "attention.jpg",
            "information.jpg",
            "none.jpg",
        ]
        proxy.sort(severity_column, Qt.DescendingOrder)
        assert self.paths(proxy) == [
            "none.jpg",
            "information.jpg",
            "attention.jpg",
            "avertissement.jpg",
            "problematique.jpg",
        ]

    def test_text_sorting_is_stable_on_path(self) -> None:
        model, proxy = self.build()
        model.clear()
        model.set_report(
            make_report(
                photos=(
                    make_photo("b.jpg", camera_model="Same"),
                    make_photo("a.jpg", camera_model="Same"),
                )
            )
        )
        proxy.sort(column_position(model, "camera"), Qt.AscendingOrder)
        assert self.paths(proxy) == ["a.jpg", "b.jpg"]

    def test_hidden_paths_are_excluded_restored_and_idempotent(self) -> None:
        _model, proxy = self.build()
        proxy.set_hidden_paths({"a.jpg", "absent.jpg"})
        assert self.paths(proxy) == ["b.jpg", "broken.jpg"]
        proxy.set_hidden_paths({"a.jpg", "absent.jpg"})
        assert self.paths(proxy) == ["b.jpg", "broken.jpg"]
        proxy.set_hidden_paths(())
        assert len(self.paths(proxy)) == 3

    def test_rejections_locked_blocks_checkbox_without_touching_status(self) -> None:
        model, proxy = self.build()
        signals: list[str] = []
        proxy.layoutChanged.connect(lambda: signals.append("layout"))

        proxy.set_rejections_locked(True)
        proxy.set_rejections_locked(True)  # idempotent
        assert signals == ["layout"]

        index = proxy.index(0, column_position(model, "reject"))
        assert not (index.flags() & Qt.ItemIsUserCheckable)
        assert proxy.setData(index, Qt.Checked, Qt.CheckStateRole) is False
        assert model.status_code("a.jpg") != PhotoStatus.REJECTED.value
        assert "gelé" in proxy.data(index, Qt.ToolTipRole)

        proxy.set_rejections_locked(False)
        assert index.flags() & Qt.ItemIsUserCheckable
        assert proxy.setData(index, Qt.Checked, Qt.CheckStateRole) is True
        assert model.status_code("a.jpg") == PhotoStatus.REJECTED.value

    def test_filter_fallback_for_test_double_model(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Tolère un double sans ``findings_for_path`` / ``severity_for_path``."""
        records = [make_photo("a.jpg"), make_photo("b.jpg")]
        stub_model = SimpleNamespace(
            _records=records,
            _findings_by_photo={"a.jpg": ["iso_high"]},
            _severity_by_photo={"a.jpg": "attention"},
            record=lambda row: records[row] if 0 <= row < len(records) else None,
            status_code=lambda _p: PhotoStatus.TO_REVIEW.value,
        )
        proxy = PhotoFilterProxy()
        monkeypatch.setattr(proxy, "sourceModel", lambda: stub_model)
        proxy.rule_filter = "iso_high"
        proxy.severity_filter = "attention"
        assert proxy.filterAcceptsRow(0, QModelIndex()) is True
        assert proxy.filterAcceptsRow(1, QModelIndex()) is False


def _photo_a_expected_display() -> dict[str, str]:
    return {
        "reject": "",
        "file": "a.jpg",
        "datetime": "2026-01-01 10:00:00",
        "dimensions": "4000×3000",
        "orientation": ORIENTATION_LABELS[Orientation.LANDSCAPE.value],
        "camera": "Canon EOS R5",
        "focal": "35 mm",
        "aperture": "f/2,8",
        "iso": "800",
        "shutter": "1/250\u00a0s",
        "gps": "Oui",
        "format": "JPEG",
        "status": "Conservée",
        "severity": "Attention",
    }


def _proxy_paths(proxy: PhotoFilterProxy) -> list[str]:
    model = cast(PhotoTableModel, proxy.sourceModel())
    paths: list[str] = []
    for row in range(proxy.rowCount()):
        relative = model.relative_path(proxy.mapToSource(proxy.row_index(row)).row())
        assert relative is not None
        paths.append(relative)
    return paths


def _report_with_findings():
    return make_report(
        photos=(photo_a(), photo_b(), broken()),
        findings=(
            make_finding("iso_high", Severity.ATTENTION, ("a.jpg",)),
            make_finding("slow_shutter", Severity.PROBLEMATIQUE, ("b.jpg",)),
        ),
    )


class TestColumnDeclarationRobustness:
    def test_permuted_columns_keep_model_and_proxy_behaviour(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        original = tuple(results_view_mod.COLUMNS)
        permuted = tuple(reversed(original))
        original_positions = {column.key: index for index, column in enumerate(original)}
        assert all(
            original_positions[column.key] != index
            for index, column in enumerate(permuted)
        )
        monkeypatch.setattr(results_view_mod, "COLUMNS", permuted)

        model = PhotoTableModel()
        model.set_report(_report_with_findings())
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)

        assert [
            model.headerData(section, Qt.Horizontal, Qt.DisplayRole)
            for section in range(model.columnCount())
        ] == [column.label for column in permuted]
        for key, old_position in original_positions.items():
            assert column_position(model, key) != old_position
        reject_column = column_position(model, "reject")
        file_column = column_position(model, "file")
        severity_column = column_position(model, "severity")

        # Affichage : chaque cellule suit sa colonne sémantique.
        values = {
            column.key: model.data(
                model.index(0, column_position(model, column.key)), Qt.DisplayRole
            )
            for column in permuted
        }
        assert values == _photo_a_expected_display()

        # Cases de rejet et verrouillage : uniquement la colonne « Rejeter ».
        assert model.flags(model.index(0, reject_column)) & Qt.ItemIsUserCheckable
        assert not (
            model.flags(model.index(0, file_column)) & Qt.ItemIsUserCheckable
        )
        checked_index = model.index(0, reject_column)
        assert model.data(checked_index, Qt.CheckStateRole) == Qt.Unchecked
        assert model.data(checked_index, Qt.UserRole) == "a.jpg"
        assert model.setData(checked_index, Qt.Checked, Qt.CheckStateRole) is True
        assert model.status_code("a.jpg") == PhotoStatus.REJECTED.value

        # Infobulles des constats : uniquement la colonne « Niveau ».
        assert (
            model.data(model.index(0, severity_column), Qt.ToolTipRole)
            == "iso_high"
        )
        assert model.data(model.index(0, reject_column), Qt.ToolTipRole) is None
        assert model.data(model.index(0, file_column), Qt.ToolTipRole) is None

        # Verrouillage du proxy : flags/setData/data visent la colonne « Rejeter ».
        proxy.set_rejections_locked(True)
        proxy_reject = proxy.index(0, reject_column)
        assert not (proxy_reject.flags() & Qt.ItemIsUserCheckable)
        assert proxy.setData(proxy_reject, Qt.Unchecked, Qt.CheckStateRole) is False
        assert "gelé" in proxy.data(proxy_reject, Qt.ToolTipRole)
        proxy_file = proxy.index(0, file_column)
        assert proxy.data(proxy_file, Qt.ToolTipRole) is None
        proxy.set_rejections_locked(False)
        assert proxy.setData(proxy_reject, Qt.Unchecked, Qt.CheckStateRole) is True
        assert model.status_code("a.jpg") == PhotoStatus.TO_REVIEW.value

    def test_permuted_columns_keep_sorting_by_semantic_identity(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            results_view_mod, "COLUMNS", tuple(reversed(results_view_mod.COLUMNS))
        )

        # Tri numérique (ISO, Focale, Dimensions) malgré le décalage des positions.
        model = PhotoTableModel()
        model.set_report(
            make_report(
                photos=(
                    make_photo(
                        "high.jpg", iso=1600, focal_length_mm=50.0,
                        width_raw=2000, height_raw=3000,
                    ),
                    make_photo(
                        "mid.jpg", iso=200, focal_length_mm=24.0,
                        width_raw=6000, height_raw=4000,
                    ),
                    make_photo(
                        "low.jpg", iso=100, focal_length_mm=None,
                        width_raw=None, height_raw=None, orientation=None,
                    ),
                )
            )
        )
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)
        iso_column = column_position(model, "iso")
        proxy.sort(iso_column, Qt.AscendingOrder)
        assert _proxy_paths(proxy) == ["low.jpg", "mid.jpg", "high.jpg"]
        proxy.sort(iso_column, Qt.DescendingOrder)
        assert _proxy_paths(proxy) == ["high.jpg", "mid.jpg", "low.jpg"]
        proxy.sort(column_position(model, "focal"), Qt.AscendingOrder)
        assert _proxy_paths(proxy) == ["low.jpg", "mid.jpg", "high.jpg"]
        proxy.sort(column_position(model, "dimensions"), Qt.DescendingOrder)
        assert _proxy_paths(proxy) == ["mid.jpg", "high.jpg", "low.jpg"]

        # Tri « Niveau » (ordre SEVERITY_ORDER, sans constat en dernier).
        severity_model = PhotoTableModel()
        severity_model.set_report(
            make_report(
                photos=(
                    make_photo("attention.jpg"),
                    make_photo("avertissement.jpg"),
                    make_photo("information.jpg"),
                    make_photo("problematique.jpg"),
                    make_photo("none.jpg"),
                )
            )
        )
        severity_model.set_findings(
            {
                "attention.jpg": ["r_attention"],
                "avertissement.jpg": ["r_avertissement"],
                "information.jpg": ["r_information"],
                "problematique.jpg": ["r_problematique"],
            },
            {
                "r_attention": "attention",
                "r_avertissement": "avertissement",
                "r_information": "information",
                "r_problematique": "problematique",
            },
        )
        severity_proxy = PhotoFilterProxy()
        severity_proxy.setSourceModel(severity_model)
        severity_column = column_position(severity_model, "severity")
        severity_proxy.sort(severity_column, Qt.AscendingOrder)
        assert _proxy_paths(severity_proxy) == [
            "problematique.jpg",
            "avertissement.jpg",
            "attention.jpg",
            "information.jpg",
            "none.jpg",
        ]
        severity_proxy.sort(severity_column, Qt.DescendingOrder)
        assert _proxy_paths(severity_proxy) == [
            "none.jpg",
            "information.jpg",
            "attention.jpg",
            "avertissement.jpg",
            "problematique.jpg",
        ]

        # Tri « Rejeter » et départage stable par chemin.
        reject_model = PhotoTableModel()
        reject_model.set_report(
            make_report(photos=(make_photo("a.jpg"), make_photo("b.jpg")))
        )
        reject_model.set_status_code("a.jpg", PhotoStatus.REJECTED.value)
        reject_proxy = PhotoFilterProxy()
        reject_proxy.setSourceModel(reject_model)
        reject_column = column_position(reject_model, "reject")
        reject_proxy.sort(reject_column, Qt.AscendingOrder)
        assert _proxy_paths(reject_proxy) == ["b.jpg", "a.jpg"]
        reject_proxy.sort(reject_column, Qt.DescendingOrder)
        assert _proxy_paths(reject_proxy) == ["a.jpg", "b.jpg"]

        camera_model = PhotoTableModel()
        camera_model.set_report(
            make_report(
                photos=(
                    make_photo("b.jpg", camera_model="Same"),
                    make_photo("a.jpg", camera_model="Same"),
                )
            )
        )
        camera_proxy = PhotoFilterProxy()
        camera_proxy.setSourceModel(camera_model)
        camera_proxy.sort(column_position(camera_model, "camera"), Qt.AscendingOrder)
        assert _proxy_paths(camera_proxy) == ["a.jpg", "b.jpg"]

    def test_added_column_renders_and_sorts_with_defaults(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        added = TableColumn(
            "objectif",
            "Objectif",
            display=lambda _model, record, _status: record.lens_model or "—",
        )
        columns = (added,) + results_view_mod.COLUMNS
        monkeypatch.setattr(results_view_mod, "COLUMNS", columns)

        model = PhotoTableModel()
        model.set_report(
            make_report(
                photos=(
                    make_photo("a.jpg", lens_model="zeta", iso=1600, camera_model="Same"),
                    make_photo("b.jpg", lens_model="alpha", iso=200, camera_model="Same"),
                    make_photo("c.jpg", lens_model=None, iso=None, camera_model="Same"),
                ),
                findings=(make_finding("iso_high", Severity.ATTENTION, ("a.jpg",)),),
            )
        )
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)

        assert model.columnCount() == len(columns)
        assert model.headerData(0, Qt.Horizontal, Qt.DisplayRole) == "Objectif"
        assert column_position(model, "objectif") == 0
        assert column_position(model, "reject") == 1
        assert column_position(model, "file") == 2

        objective_column = column_position(model, "objectif")
        assert [
            model.data(model.index(row, objective_column), Qt.DisplayRole)
            for row in range(3)
        ] == ["zeta", "alpha", "—"]
        assert model.data(
            model.index(0, column_position(model, "file")), Qt.DisplayRole
        ) == "a.jpg"
        assert model.data(
            model.index(0, column_position(model, "status")), Qt.DisplayRole
        ) == "Conservée"
        assert model.data(
            model.index(0, column_position(model, "severity")), Qt.DisplayRole
        ) == "Attention"
        assert (
            model.data(
                model.index(0, column_position(model, "severity")), Qt.ToolTipRole
            )
            == "iso_high"
        )
        reject_column = column_position(model, "reject")
        assert model.flags(model.index(0, reject_column)) & Qt.ItemIsUserCheckable
        assert not (model.flags(model.index(0, objective_column)) & Qt.ItemIsUserCheckable)

        # Tri par défaut (texte du rendu) sur la nouvelle colonne.
        proxy.sort(objective_column, Qt.AscendingOrder)
        assert _proxy_paths(proxy) == ["b.jpg", "a.jpg", "c.jpg"]
        proxy.sort(objective_column, Qt.DescendingOrder)
        assert _proxy_paths(proxy) == ["c.jpg", "a.jpg", "b.jpg"]

        # Les colonnes existantes conservent leur tri numérique malgré le décalage.
        proxy.sort(column_position(model, "iso"), Qt.AscendingOrder)
        assert _proxy_paths(proxy) == ["c.jpg", "b.jpg", "a.jpg"]

    @pytest.mark.parametrize("removed_key", ["dimensions", "severity", "reject"])
    def test_removing_declared_column_keeps_remaining_behaviour(
        self, monkeypatch: pytest.MonkeyPatch, removed_key: str
    ) -> None:
        removed = tuple(
            column for column in results_view_mod.COLUMNS if column.key != removed_key
        )
        assert len(removed) == len(results_view_mod.COLUMNS) - 1
        monkeypatch.setattr(results_view_mod, "COLUMNS", removed)

        model = PhotoTableModel()
        model.set_report(_report_with_findings())
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)

        assert model.columnCount() == len(removed)
        assert model.column_index(removed_key) is None
        assert [
            model.headerData(section, Qt.Horizontal, Qt.DisplayRole)
            for section in range(model.columnCount())
        ] == [column.label for column in removed]
        assert [
            model.column_key(section) for section in range(model.columnCount())
        ] == [column.key for column in removed]

        # Aucun décalage d'affichage : chaque colonne restante rend sa valeur.
        expected = {
            key: value
            for key, value in _photo_a_expected_display().items()
            if key != removed_key
        }
        actual = {
            column.key: model.data(
                model.index(0, column_position(model, column.key)), Qt.DisplayRole
            )
            for column in removed
        }
        assert actual == expected

        for section in range(model.columnCount()):
            key = model.column_key(section)
            is_checkable = bool(
                model.flags(model.index(0, section)) & Qt.ItemIsUserCheckable
            )
            assert is_checkable is (key == "reject")
            tooltip = model.data(model.index(0, section), Qt.ToolTipRole)
            if key == "severity":
                assert tooltip == "iso_high"
            else:
                assert tooltip is None

        # Toutes les colonnes restantes se trient sans accès à une position invalide.
        for section in range(model.columnCount()):
            proxy.sort(section, Qt.AscendingOrder)
            assert proxy.rowCount() == 3
        proxy.sort(column_position(model, "iso"), Qt.AscendingOrder)
        assert _proxy_paths(proxy) == ["b.jpg", "broken.jpg", "a.jpg"]
        if model.column_index("reject") is not None:
            reject_column = column_position(model, "reject")
            assert model.setData(
                model.index(0, reject_column), Qt.Checked, Qt.CheckStateRole
            ) is True
            proxy.set_rejections_locked(True)
            locked = proxy.index(0, column_position(model, "reject"))
            assert not (locked.flags() & Qt.ItemIsUserCheckable)
            proxy.set_rejections_locked(False)


_COLUMN_GUARD_FILES = (
    Path(__file__).resolve().parents[2] / "gui" / "results_view.py",
    Path(__file__).resolve().parents[2] / "gui" / "results_panel.py",
)
_COLUMN_POSITION_METHODS = frozenset({
    "setColumnWidth",
    "sortByColumn",
    "setItemDelegateForColumn",
    "columnWidth",
    "setColumnHidden",
    "resizeColumnToContents",
    "setSortIndicator",
    "setSortIndicatorSection",
    "resizeSection",
    "hideColumn",
    "showColumn",
    "setModelColumn",
})


def _is_numeric_literal(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (int, float)) and not isinstance(node.value, bool)
    return (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub)
        and _is_numeric_literal(node.operand)
    )


def _numeric_literal_value(node: ast.AST) -> int | float:
    if isinstance(node, ast.UnaryOp):
        return -_numeric_literal_value(node.operand)
    assert isinstance(node, ast.Constant)
    return node.value


def _integer_literals(node: ast.AST) -> list[int]:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        value = _numeric_literal_value(node)
        return [value] if isinstance(value, int) else []
    if isinstance(node, ast.Constant):
        if isinstance(node.value, int) and not isinstance(node.value, bool):
            return [node.value]
        return []
    values: list[int] = []
    for child in ast.iter_child_nodes(node):
        values.extend(_integer_literals(child))
    return values


def _mentions_column(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if (
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and child.func.attr == "column"
        ):
            return True
        if isinstance(child, ast.Name) and child.id.lower() in {
            "column", "col", "section",
        }:
            return True
    return False


def _call_argument(call: ast.Call, position: int, keyword: str) -> ast.AST | None:
    if len(call.args) > position:
        return call.args[position]
    for item in call.keywords:
        if item.arg == keyword:
            return item.value
    return None


def _positional_column_violations(source: str, filename: str) -> list[str]:
    tree = ast.parse(source, filename=filename)
    violations: list[str] = []

    def flag(node: ast.AST, message: str) -> None:
        violations.append(f"{filename}:{getattr(node, 'lineno', 0)}: {message}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            for operator, left, right in zip(
                node.ops, operands[:-1], operands[1:], strict=True
            ):
                if not (_mentions_column(left) or _mentions_column(right)):
                    continue
                other = right if _mentions_column(left) else left
                values = _integer_literals(other)
                if not values:
                    continue
                if isinstance(operator, (ast.Eq, ast.NotEq, ast.In, ast.NotIn)):
                    flag(node, "comparaison de colonne avec une position littérale")
                elif isinstance(operator, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
                    if any(value != 0 for value in values):
                        flag(node, "borne de colonne en position littérale")

        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            method = node.func.attr
            if method in _COLUMN_POSITION_METHODS:
                argument = _call_argument(node, 0, "column")
                if argument is not None and _is_numeric_literal(argument):
                    flag(node, f"{method}() avec une position de colonne littérale")
            elif method == "selectedRows":
                argument = _call_argument(node, 0, "column")
                if argument is not None and _is_numeric_literal(argument):
                    flag(node, "selectedRows() avec une position de colonne littérale")
            elif method in {"index", "sibling"}:
                argument = _call_argument(node, 1, "column")
                if argument is not None and _is_numeric_literal(argument):
                    value = _numeric_literal_value(argument)
                    # index(row, 0) reste l'ancre de ligne Qt légitime.
                    if not (method == "index" and isinstance(value, int) and value == 0):
                        flag(
                            node,
                            f"{method}() avec une position de colonne littérale",
                        )
            elif method == "siblingAtColumn":
                argument = _call_argument(node, 0, "column")
                if argument is not None and _is_numeric_literal(argument):
                    flag(node, "siblingAtColumn() avec une position de colonne littérale")

        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = node.value
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if value is None or not isinstance(value, (ast.Set, ast.Tuple, ast.List)):
                continue
            if not value.elts or not all(
                _is_numeric_literal(element) for element in value.elts
            ):
                continue
            names = [
                child.id for target in targets for child in ast.walk(target)
                if isinstance(child, ast.Name)
            ]
            if any(
                "COLUMN" in name.upper() or "COLONNE" in name.upper()
                for name in names
            ):
                flag(node, "déclaration de positions de colonnes en littéraux")

    return violations


class TestNoPositionalColumnAccess:
    def test_guard_detects_positional_column_patterns(self) -> None:
        source = (
            "def f(column, index, model, table):\n"
            "    table.setColumnWidth(0, 60)\n"
            "    table.sortByColumn(1, None)\n"
            "    table.setItemDelegateForColumn(0, None)\n"
            "    return column == 13, model.index(0, 13), model.sibling(0, 1)\n"
            "NUMERIC_COLUMNS = {3, 6, 7, 8, 9}\n"
            "OK = model.index(0, 0)\n"
        )
        violations = _positional_column_violations(source, "exemple.py")
        assert len(violations) == 7
        assert any("setColumnWidth()" in item for item in violations)
        assert any("sortByColumn()" in item for item in violations)
        assert any("setItemDelegateForColumn()" in item for item in violations)
        assert any("comparaison de colonne" in item for item in violations)
        assert any("index()" in item for item in violations)
        assert any("sibling()" in item for item in violations)
        assert any("déclaration de positions" in item for item in violations)
        assert all("OK = model.index(0, 0)" not in item for item in violations)

    def test_table_scope_has_no_positional_column_access(self) -> None:
        violations: list[str] = []
        for path in _COLUMN_GUARD_FILES:
            violations.extend(
                _positional_column_violations(
                    path.read_text(encoding="utf-8"), path.name
                )
            )
        assert not violations, "\n".join(violations)
