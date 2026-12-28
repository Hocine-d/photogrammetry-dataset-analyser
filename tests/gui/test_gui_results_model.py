"""Tests Qt du modèle et du proxy de résultats (``gui/results_view.py``).

Couvre ``TestHelpers`` (helpers d'état et de rôle), ``PhotoTableModel``
(colonnes, statuts, signalements, gel) et ``PhotoFilterProxy`` (filtres,
tri, chemins masqués et verrouillage des rejets).
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PySide6.QtCore import QModelIndex, Qt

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
    _is_checked,
    _role_value,
    display_status_label,
)
from rules.profile import group_key
from tests.factories import make_finding, make_photo, make_report
from tests.gui.results_view_helpers import broken, photo_a, photo_b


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
        assert model.rowCount() == 3
        assert model.rowCount(model.index(0, 0)) == 0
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
        assert model.headerData(0, Qt.Horizontal, Qt.DisplayRole) == "Rejeter"
        assert model.headerData(0, Qt.Horizontal, Qt.TextAlignmentRole) == Qt.AlignCenter
        assert model.headerData(0, Qt.Vertical, Qt.DisplayRole) is None
        assert model.headerData(99, Qt.Horizontal, Qt.DisplayRole) is None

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
        assert model.data(model.index(0, 13), Qt.DisplayRole) == "Problématique"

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
        index = model.index(0, 0)
        values = {
            column: model.data(model.index(0, column), Qt.DisplayRole)
            for column in range(len(COLUMNS))
        }
        assert values[0] == ""
        assert values[1] == "a.jpg"
        assert values[2] == "2026-01-01 10:00:00"
        assert values[3] == "4000×3000"
        assert values[4] == ORIENTATION_LABELS[Orientation.LANDSCAPE.value]
        assert values[5] == "Canon EOS R5"
        assert values[6] == "35 mm"
        assert values[7] == "f/2,8"
        assert values[8] == "800"
        assert values[9] == "1/250\u00a0s"
        assert values[10] == "Oui"
        assert values[11] == "JPEG"
        assert values[12] == "Conservée"
        assert values[13] == "Attention"
        assert model.data(index, Qt.TextAlignmentRole) == Qt.AlignCenter
        assert model.data(model.index(0, 0), Qt.UserRole) == "a.jpg"

        broken_values = [
            model.data(model.index(1, column), Qt.DisplayRole)
            for column in (2, 3, 4, 5, 6, 7, 8, 9, 11)
        ]
        assert broken_values == ["—"] * 9
        assert model.data(model.index(1, 10), Qt.DisplayRole) == "Non"
        assert model.data(model.index(1, 12), Qt.DisplayRole) == "Non exploitable"
        assert model.data(model.index(1, 13), Qt.DisplayRole) == "—"

    def test_check_state_and_flags(self) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(), broken())))

        assert model.flags(model.index(0, 0)) & Qt.ItemIsUserCheckable
        assert not (model.flags(model.index(0, 1)) & Qt.ItemIsUserCheckable)
        assert not (model.flags(model.index(1, 0)) & Qt.ItemIsUserCheckable)
        assert model.data(model.index(0, 0), Qt.CheckStateRole) == Qt.Unchecked
        assert model.data(model.index(1, 0), Qt.CheckStateRole) is None
        assert model.flags(model.index(-1, -1)) == Qt.NoItemFlags

    def test_set_data_toggles_rejection(self) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(), broken())))
        toggles: list[tuple[str, bool]] = []
        model.rejectionToggled.connect(
            lambda path, rejected: toggles.append((path, rejected))
        )
        index = model.index(0, 0)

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
        locked = model.index(1, 0)
        assert model.setData(locked, Qt.Checked, Qt.CheckStateRole) is False
        assert model.setData(model.index(0, 1), Qt.Checked, Qt.CheckStateRole) is False
        assert model.setData(model.index(0, 0), Qt.Checked, Qt.EditRole) is False
        assert model.setData(model.index(-1, 0), Qt.Checked, Qt.CheckStateRole) is False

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
        assert model.data(model.index(0, 13), Qt.DisplayRole) == "Problématique"
        assert model.data(model.index(1, 13), Qt.DisplayRole) == "Information"
        assert model.data(model.index(0, 13), Qt.ToolTipRole) == "iso_high"
        assert model.data(model.index(0, 1), Qt.ToolTipRole) is None

    def test_unknown_severity_defaults_to_information(self) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(),)))
        model.set_findings({"a.jpg": ["custom_rule"]}, {"custom_rule": "hors_barème"})
        assert model.data(model.index(0, 13), Qt.DisplayRole) == "Information"

    def test_clear(self) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(),)))
        model.clear()
        assert model.rowCount() == 0
        assert model.paths() == []
        assert model.row_of("a.jpg") is None
        assert model.data(model.index(0, 0)) is None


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
            relative = model.relative_path(proxy.mapToSource(proxy.index(row, 0)).row())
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
        proxy.sort(8, Qt.AscendingOrder)
        assert self.paths(proxy) == ["low.jpg", "mid.jpg", "high.jpg"]
        proxy.sort(8, Qt.DescendingOrder)
        assert self.paths(proxy) == ["high.jpg", "mid.jpg", "low.jpg"]

        # Colonne 6 (Focale) : valeur absente (float("-inf")) en premier en croissant.
        proxy.sort(6, Qt.AscendingOrder)
        assert self.paths(proxy) == ["low.jpg", "mid.jpg", "high.jpg"]

        # Colonne 3 (Dimensions) : 0 (None) < 6M < 24M.
        proxy.sort(3, Qt.DescendingOrder)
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

        proxy.sort(0, Qt.AscendingOrder)
        assert self.paths(proxy) == ["b.jpg", "a.jpg"]
        proxy.sort(0, Qt.DescendingOrder)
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

        proxy.sort(13, Qt.AscendingOrder)
        assert self.paths(proxy) == [
            "problematique.jpg",
            "avertissement.jpg",
            "attention.jpg",
            "information.jpg",
            "none.jpg",
        ]
        proxy.sort(13, Qt.DescendingOrder)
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
        proxy.sort(5, Qt.AscendingOrder)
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

        index = proxy.index(0, 0)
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
