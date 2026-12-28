"""Tests de la vue « Profil dataset » (``gui/profile_view.py``)."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import cast

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QEnterEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFrame, QGridLayout, QLabel

from core.models import SEVERITY_LABELS, SEVERITY_ORDER, Severity
from gui.photo_detail import MUTED_COLOR, SEVERITY_COLORS
from gui.profile_view import MAX_ROWS, GroupRow, ProfileView, _muted
from rules.catalog import RULE_CATALOG, RuleCategory, ordered_rule_ids, rule_category
from rules.messages import fr_percent, fr_shutter
from rules.profile import GROUP_KINDS, UNSPECIFIED_LABEL, ProfileGroup, build_groups
from tests.factories import make_finding, make_photo, make_report


def texts(widget) -> list[str]:
    return [label.text() for label in widget.findChildren(QLabel)]


@pytest.fixture(autouse=True)
def _flush_qt_deferred_deletes():
    """Draine les suppressions différées avant le test suivant.

    ``ProfileView.clear()``/``set_report()`` remplacent le widget du
    ``QScrollArea`` : les anciens widgets sont détruits immédiatement et des
    événements différés peuvent encore les référencer dans le test suivant.
    """
    yield
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app = QApplication.instance()
    if app is not None:
        app.processEvents()


def _cards_by_title(view: ProfileView) -> dict[str, QFrame]:
    holder = view.widget()
    assert holder is not None
    cards: dict[str, QFrame] = {}
    for card in holder.findChildren(QFrame, "profileCard"):
        title_label = card.findChild(QLabel, "profileSectionTitle")
        assert title_label is not None
        cards[title_label.text()] = card
    return cards


def _card_direct_labels(card: QFrame) -> list[QLabel]:
    """Retourne les ``QLabel`` appartenant directement à la carte (hors ``GroupRow``)."""
    return [lbl for lbl in card.findChildren(QLabel) if lbl.parentWidget() is card]


def _attention_entries(card: QFrame) -> list[tuple[str, str, str, str]]:
    """Extrait ``(niveau, style_pill, message, recommandation)`` dans l'ordre affiché."""
    layout = card.layout()
    assert layout is not None
    entries: list[tuple[str, str, str, str]] = []
    for idx in range(1, layout.count()):
        item = layout.itemAt(idx)
        assert item is not None
        row = item.layout()
        if row is None:
            continue
        pill_item = row.itemAt(0)
        texts_item = row.itemAt(1)
        assert pill_item is not None
        assert texts_item is not None
        pill = pill_item.widget()
        texts_layout = texts_item.layout()
        assert isinstance(pill, QLabel)
        assert texts_layout is not None
        msg_item = texts_layout.itemAt(0)
        rec_item = texts_layout.itemAt(1)
        assert msg_item is not None
        assert rec_item is not None
        msg_lbl = msg_item.widget()
        rec_lbl = rec_item.widget()
        assert isinstance(msg_lbl, QLabel)
        assert isinstance(rec_lbl, QLabel)
        entries.append((pill.text(), pill.styleSheet(), msg_lbl.text(), rec_lbl.text()))
    return entries


def _first_rule_in_category(category: RuleCategory) -> str:
    for rule_id in ordered_rule_ids(RULE_CATALOG):
        if rule_category(rule_id) is category:
            return rule_id
    raise AssertionError(f"Aucune règle trouvée pour la catégorie {category!r}")


class TestGroupRow:
    def test_muted_helper_applies_color_wrap_and_optional_italic(self, qtbot) -> None:
        plain = _muted("Texte neutre")
        qtbot.addWidget(plain)
        assert plain.text() == "Texte neutre"
        assert plain.wordWrap() is True
        assert f"color: {MUTED_COLOR};" in plain.styleSheet()
        assert "italic" not in plain.styleSheet()

        styled = _muted("Note", italic=True, wrap=False)
        qtbot.addWidget(styled)
        assert styled.wordWrap() is False
        assert f"color: {MUTED_COLOR};" in styled.styleSheet()
        assert "font-style: italic;" in styled.styleSheet()

    def test_labels_tooltip_cursor_and_mouse_transparency(self, qtbot) -> None:
        groups = build_groups(
            (
                make_photo("a.jpg", camera_make="Canon", camera_model="EOS R5"),
                make_photo("b.jpg"),
            )
        )
        canon_group = next(g for g in groups["camera"] if g.key is not None)
        row = GroupRow(canon_group)
        qtbot.addWidget(row)

        assert row.group == canon_group
        assert row._hover is False
        assert row.cursor().shape() == Qt.PointingHandCursor
        assert row.toolTip() == f"{canon_group.label}\nCliquer pour filtrer le tableau sur ce groupe"

        child_labels = row.findChildren(QLabel)
        assert len(child_labels) == 2
        assert child_labels[0].text() == "Canon EOS R5"
        assert child_labels[1].text() == f"1 \u00b7 {fr_percent(0.5)}"
        for lbl in child_labels:
            assert lbl.testAttribute(Qt.WA_TransparentForMouseEvents) is True
            assert "background: transparent;" in lbl.styleSheet()

    def test_labels_force_plain_text_and_tooltip_is_escaped(self, qtbot) -> None:
        group = ProfileGroup("camera", "k", "<b>Canon</b> & Co", 2, 0.5)
        row = GroupRow(group)
        qtbot.addWidget(row)

        assert row.toolTip() == (
            "&lt;b&gt;Canon&lt;/b&gt; &amp; Co\n"
            "Cliquer pour filtrer le tableau sur ce groupe"
        )
        labels = row.findChildren(QLabel)
        assert len(labels) == 2
        assert labels[0].text() == "<b>Canon</b> & Co"
        assert all(label.textFormat() == Qt.PlainText for label in labels)

    def test_hover_events_update_state(self, qtbot) -> None:
        group = SimpleNamespace(kind="camera", key="canon", label="Canon EOS R5", count=3, share=0.5)
        row = GroupRow(cast(ProfileGroup, group))
        qtbot.addWidget(row)
        row.resize(220, 28)

        QApplication.sendEvent(row, QEnterEvent(QPointF(5, 5), QPointF(5, 5), QPointF(5, 5)))
        assert row._hover is True

        QApplication.sendEvent(row, QEvent(QEvent.Type.Leave))
        assert row._hover is False

    @pytest.mark.parametrize("share", [0.0, 0.5, 1.0, 1.5])
    def test_click_filtering_and_paint_edge_cases(self, qtbot, share: float) -> None:
        group = SimpleNamespace(kind="camera", key="k", label="Cam", count=1, share=share)
        row = GroupRow(cast(ProfileGroup, group))
        qtbot.addWidget(row)
        row.resize(220, 28)
        row.show()
        QApplication.processEvents()

        clicks: list[int] = []
        row.clicked.connect(lambda: clicks.append(1))

        # Clic gauche dans la ligne -> émet clicked.
        qtbot.mouseClick(row, Qt.MouseButton.LeftButton)
        assert len(clicks) == 1

        # Clic droit -> ignoré.
        qtbot.mouseClick(row, Qt.MouseButton.RightButton)
        assert len(clicks) == 1

        # Relâchement gauche hors du rectangle -> ignoré.
        QTest.mouseRelease(
            row,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
            QPoint(-10, -10),
        )
        assert len(clicks) == 1

        # Peinture normale et au survol (y compris share=0 et share>1).
        assert not row.grab().isNull()
        row._hover = True
        assert not row.grab().isNull()


class TestProfileView:
    def test_initial_state_invites_analysis(self, qtbot) -> None:
        view = ProfileView()
        qtbot.addWidget(view)

        assert view.widgetResizable() is True
        assert view.frameShape() == QFrame.NoFrame
        holder = view.widget()
        assert holder is not None
        assert holder.findChild(QLabel, "profileTitle") is None
        assert _cards_by_title(view) == {}
        assert any("Lancez une analyse" in text for text in texts(view))

    def test_empty_dataset_renders_eight_grid_cards_and_no_acquisition_card(self, qtbot) -> None:
        view = ProfileView()
        qtbot.addWidget(view)
        view.set_report(make_report(photos=(), findings=()))

        holder = view.widget()
        assert holder is not None
        assert any("0 photographies" in text for text in texts(view))

        cards = _cards_by_title(view)
        assert "Points d'attention du dataset" in cards
        assert "Acquisition et exposition" not in cards
        for _, kind_title in GROUP_KINDS:
            card = cards[kind_title]
            assert card.findChildren(GroupRow) == []
            assert "aucune donnée" in [lbl.text() for lbl in _card_direct_labels(card)]

        holder_layout = holder.layout()
        assert holder_layout is not None
        grid: QGridLayout | None = None
        for idx in range(holder_layout.count()):
            item = holder_layout.itemAt(idx)
            if item is None:
                continue
            layout = item.layout()
            if isinstance(layout, QGridLayout):
                grid = layout
                break
        assert grid is not None
        assert grid.columnStretch(0) == 1
        assert grid.columnStretch(1) == 1
        for idx, (_, kind_title) in enumerate(GROUP_KINDS):
            item = grid.itemAtPosition(idx // 2, idx % 2)
            assert item is not None
            card_widget = item.widget()
            assert card_widget is not None
            assert card_widget is cards[kind_title]

    def test_report_shows_header_and_groups(self, qtbot) -> None:
        photos = (
            make_photo("a.jpg", camera_make="Canon", camera_model="EOS R5"),
            make_photo("b.jpg", camera_make="Canon", camera_model="EOS R5"),
            make_photo("c.jpg", camera_make="Nikon", camera_model="Z7"),
        )
        view = ProfileView()
        qtbot.addWidget(view)
        view.set_report(make_report(photos=photos))

        content = texts(view)
        assert "Profil dataset" in content
        assert any("3 photographies" in text for text in content)
        camera_rows = _cards_by_title(view)[dict(GROUP_KINDS)["camera"]].findChildren(GroupRow)
        labels = [row.group.label for row in camera_rows]
        assert labels == ["Canon EOS R5", "Nikon Z7"]
        assert camera_rows[0].group.count == 2
        assert camera_rows[0].group.share == 2 / 3

    def test_profile_labels_force_plain_text(self, qtbot) -> None:
        view = ProfileView()
        qtbot.addWidget(view)
        view.set_report(
            make_report(
                photos=(
                    make_photo(
                        "a.jpg",
                        camera_make="<b>Canon</b>",
                        camera_model="R5 & Co",
                    ),
                ),
                findings=(
                    make_finding(
                        "camera_summary",
                        Severity.ATTENTION,
                        ("a.jpg",),
                        message="<b>Alerte</b>",
                        recommendation="<i>Corriger</i>",
                    ),
                ),
            )
        )
        labels = view.findChildren(QLabel)
        assert labels
        assert all(label.textFormat() == Qt.PlainText for label in labels)
        assert any("<b>Alerte</b>" in label.text() for label in labels)
        assert any("<i>Corriger</i>" in label.text() for label in labels)

    def test_group_requested_on_real_clicks_including_unspecified(self, qtbot) -> None:
        photos = (
            make_photo("a.jpg", camera_make="Canon", camera_model="EOS R5", format="JPEG"),
            make_photo("b.jpg", camera_make="Nikon", camera_model="Z7", format="TIFF"),
            make_photo("c.jpg", camera_make=None, camera_model=None, format="JPEG"),
        )
        view = ProfileView()
        qtbot.addWidget(view)
        view.set_report(make_report(photos=photos))
        view.resize(900, 900)
        view.show()
        QApplication.processEvents()

        received: list[tuple[str, object, str]] = []
        view.group_requested.connect(
            lambda kind, key, label: received.append((kind, key, label))
        )

        cards = _cards_by_title(view)
        camera_rows = cards[dict(GROUP_KINDS)["camera"]].findChildren(GroupRow)
        format_rows = cards[dict(GROUP_KINDS)["format"]].findChildren(GroupRow)
        clicked_rows = [*camera_rows, format_rows[1]]
        for row in clicked_rows:
            qtbot.mouseClick(row, Qt.MouseButton.LeftButton)

        assert received == [(row.group.kind, row.group.key, row.group.label) for row in clicked_rows]
        assert ("camera", "nikon z7", "Nikon Z7") in received
        assert ("camera", None, UNSPECIFIED_LABEL) in received

    def test_attention_card_filters_non_profile_and_findings_without_recommendation(
        self, qtbot
    ) -> None:
        photo_rule = _first_rule_in_category(RuleCategory.PHOTO)
        subset_rule = _first_rule_in_category(RuleCategory.SUBSET)
        findings = (
            make_finding(
                "multi_camera",
                Severity.ATTENTION,
                (),
                message="Deux appareils différents",
                recommendation="Utiliser un seul appareil",
            ),
            make_finding(
                "camera_summary",
                Severity.INFORMATION,
                (),
                message="Un appareil identifié",
            ),
            make_finding(
                photo_rule,
                Severity.ATTENTION,
                ("a.jpg",),
                message="Anomalie photo",
                recommendation="Rec photo à ignorer",
            ),
            make_finding(
                subset_rule,
                Severity.ATTENTION,
                (),
                message="Constat lot",
                recommendation="Rec lot à ignorer",
            ),
            make_finding(
                "regle_hors_catalogue",
                Severity.ATTENTION,
                (),
                message="Hors catalogue",
                recommendation="Rec hors catalogue à ignorer",
            ),
        )
        view = ProfileView()
        qtbot.addWidget(view)
        view.set_report(make_report(photos=(make_photo(),), findings=findings))

        card = _cards_by_title(view)["Points d'attention du dataset"]
        entries = _attention_entries(card)
        assert len(entries) == 1
        assert entries[0][2] == "Deux appareils différents"
        assert entries[0][3] == "Utiliser un seul appareil"

        content = texts(view)
        assert "Un appareil identifié" not in content
        assert "Anomalie photo" not in content
        assert "Constat lot" not in content
        assert "Hors catalogue" not in content

    def test_attention_card_sorts_by_severity_order_and_renders_pills(self, qtbot) -> None:
        profile_rules = ("ignored_files", "gps_coverage", "time_regularity", "capture_span")
        findings = tuple(
            make_finding(
                profile_rules[idx % len(profile_rules)],
                severity=Severity(sev_value),
                message=f"Message {sev_value}",
                recommendation=f"Rec {sev_value}",
            )
            for idx, sev_value in enumerate(reversed(SEVERITY_ORDER))
        )
        view = ProfileView()
        qtbot.addWidget(view)
        view.set_report(make_report(photos=(make_photo(),), findings=findings))

        card = _cards_by_title(view)["Points d'attention du dataset"]
        entries = _attention_entries(card)
        assert len(entries) == len(SEVERITY_ORDER)
        for expected_sev, (pill_text, pill_style, msg, rec) in zip(
            SEVERITY_ORDER, entries, strict=True
        ):
            assert pill_text == SEVERITY_LABELS.get(expected_sev, expected_sev)
            assert SEVERITY_COLORS.get(expected_sev, MUTED_COLOR) in pill_style
            assert msg == f"Message {expected_sev}"
            assert rec == f"Rec {expected_sev}"

    def test_homogeneous_dataset_attention_message(self, qtbot) -> None:
        view = ProfileView()
        qtbot.addWidget(view)
        view.set_report(make_report(photos=(make_photo(),)))
        assert any(
            "Aucun point d'attention" in text for text in texts(view)
        )

    def test_acquisition_card_exposes_ordered_lines_and_exposure(self, qtbot) -> None:
        t0 = datetime(2024, 5, 16, 10, 0)
        photos = (
            make_photo("a.jpg", datetime_original=t0),
            make_photo("b.jpg", datetime_original=t0 + timedelta(minutes=20)),
        )
        findings = (
            # Ordre mélangé pour vérifier l'ordre imposé par la carte.
            make_finding(
                "ignored_files",
                Severity.INFORMATION,
                (),
                message="2 fichiers ignorés",
            ),
            make_finding(
                "exposure_distribution",
                Severity.INFORMATION,
                (),
                message="Distribution",
                details={
                    "iso": {"min": 100, "median": 200, "max": 6400},
                    "aperture": {"min": 2.8, "median": 4.0, "max": 8.0},
                    "exposure_time": {"min": 0.001, "median": 0.01, "max": 0.1},
                },
            ),
            make_finding(
                "time_regularity",
                Severity.INFORMATION,
                (),
                message="Cadence non mesurable",
            ),
            # Le message brut de capture_span n'est plus recopié : la plage
            # affichée est recalculée par format_time_sessions().
            make_finding(
                "capture_span",
                Severity.INFORMATION,
                (),
                message="Acquisition sur 2 jours",
            ),
            # Avec recommandation -> uniquement dans Points d'attention.
            make_finding(
                "capture_span",
                Severity.ATTENTION,
                (),
                message="Plage étendue",
                recommendation="Vérifier les sessions.",
            ),
        )
        view = ProfileView()
        qtbot.addWidget(view)
        view.set_report(make_report(photos=photos, findings=findings))

        cards = _cards_by_title(view)
        acq_card = cards["Acquisition et exposition"]
        assert [lbl.text() for lbl in _card_direct_labels(acq_card)] == [
            "Acquisition et exposition",
            "16/05/2024 10:00 → 10:20 (20 min)",
            "Cadence non mesurable",
            "ISO : min 100 · médiane 200 · max 6400",
            "Ouverture : min f/2,8 · médiane f/4 · max f/8",
            f"Vitesse : min {fr_shutter(0.001)} · médiane {fr_shutter(0.01)} · max {fr_shutter(0.1)}",
            "2 fichiers ignorés",
        ]
        attention_messages = [
            entry[2] for entry in _attention_entries(cards["Points d'attention du dataset"])
        ]
        assert attention_messages == ["Plage étendue"]

    def test_acquisition_card_sessions_flags_suspicious_dates_and_undated(
        self, qtbot
    ) -> None:
        t0 = datetime(2024, 5, 16, 9, 0)
        photos = (
            make_photo("a.jpg", datetime_original=t0),
            make_photo("b.jpg", datetime_original=t0 + timedelta(minutes=5)),
            make_photo("c.jpg", datetime_original=t0 + timedelta(hours=1)),
            make_photo("bad.jpg", datetime_original=datetime(2000, 1, 1, 10, 0)),
            make_photo("undated.jpg"),
        )
        view = ProfileView()
        qtbot.addWidget(view)
        view.set_report(make_report(photos=photos))

        card = _cards_by_title(view)["Acquisition et exposition"]
        labels = [lbl.text() for lbl in _card_direct_labels(card)]
        assert labels[1] == (
            "Session 1 · 2 photographies : "
            "16/05/2024 09:00 → 09:05 (5 min)"
        )
        assert labels[2] == "Session 2 · 1 photographie : 16/05/2024 10:00"
        assert "<span style='color:#f59e0b;'>1 photographie sans date</span>" in labels
        assert (
            "<span style='color:#f59e0b;'>1 date suspecte ignorée : 01/01/2000</span>"
            in labels
        )

    def test_acquisition_card_hidden_when_empty_or_only_recommendations_or_gps(
        self, qtbot
    ) -> None:
        findings = (
            make_finding("gps_coverage", Severity.INFORMATION, (), message="GPS absent"),
            make_finding(
                "capture_span",
                Severity.ATTENTION,
                (),
                message="Plage longue",
                recommendation="Regrouper par session.",
            ),
            make_finding("exposure_distribution", Severity.INFORMATION, (), details={}),
        )
        view = ProfileView()
        qtbot.addWidget(view)
        view.set_report(make_report(photos=(make_photo(),), findings=findings))

        assert "Acquisition et exposition" not in _cards_by_title(view)

    def test_acquisition_card_skips_missing_or_empty_exposure_entries(self, qtbot) -> None:
        findings = (
            make_finding(
                "exposure_distribution",
                Severity.INFORMATION,
                (),
                details={
                    "iso": {"min": 100, "median": 200, "max": 400},
                    "aperture": None,
                    "exposure_time": {},
                },
            ),
        )
        view = ProfileView()
        qtbot.addWidget(view)
        view.set_report(make_report(photos=(make_photo(),), findings=findings))

        acq_card = _cards_by_title(view)["Acquisition et exposition"]
        assert [lbl.text() for lbl in _card_direct_labels(acq_card)] == [
            "Acquisition et exposition",
            "ISO : min 100 · médiane 200 · max 400",
        ]

    def test_group_card_subtitles_and_exact_max_rows_boundary(self, qtbot) -> None:
        camera_title = dict(GROUP_KINDS)["camera"]
        view = ProfileView()
        qtbot.addWidget(view)

        # 0 groupe connu + 1 « Non renseigné » -> « aucune donnée ».
        view.set_report(make_report(photos=(make_photo("missing.jpg"),)))
        card_none = _cards_by_title(view)[camera_title]
        assert "aucune donnée" in [lbl.text() for lbl in _card_direct_labels(card_none)]
        assert len(card_none.findChildren(GroupRow)) == 1
        assert card_none.findChildren(GroupRow)[0].group.key is None

        # 1 groupe connu + 1 « Non renseigné » -> « 1 groupe ».
        view.set_report(
            make_report(
                photos=(
                    make_photo("a.jpg", camera_model="Cam 1"),
                    make_photo("b.jpg"),
                )
            )
        )
        card_one = _cards_by_title(view)[camera_title]
        assert "1 groupe" in [lbl.text() for lbl in _card_direct_labels(card_one)]
        assert len(card_one.findChildren(GroupRow)) == 2

        # Exactement MAX_ROWS groupes -> aucune troncature.
        exact_photos = tuple(
            make_photo(f"{idx}.jpg", camera_model=f"Camera {idx}")
            for idx in range(MAX_ROWS)
        )
        view.set_report(make_report(photos=exact_photos))
        card_exact = _cards_by_title(view)[camera_title]
        assert len(card_exact.findChildren(GroupRow)) == MAX_ROWS
        direct_texts = [lbl.text() for lbl in _card_direct_labels(card_exact)]
        assert f"{MAX_ROWS} groupes" in direct_texts
        assert not any(text.startswith("+ ") for text in direct_texts)

    @pytest.mark.parametrize(
        ("known_count", "with_unspecified", "expected_summary"),
        [
            (MAX_ROWS + 1, False, "+ 1 autre groupe"),
            (MAX_ROWS + 2, False, "+ 2 autres groupes"),
            (MAX_ROWS, True, "+ 1 autre groupe"),
            (MAX_ROWS + 1, True, "+ 2 autres groupes"),
        ],
    )
    def test_group_list_truncation_with_and_without_unspecified(
        self,
        qtbot,
        known_count: int,
        with_unspecified: bool,
        expected_summary: str,
    ) -> None:
        photos = tuple(
            make_photo(f"{index}.jpg", camera_model=f"Camera {index}")
            for index in range(known_count)
        )
        if with_unspecified:
            photos = photos + (make_photo("unknown.jpg"),)

        view = ProfileView()
        qtbot.addWidget(view)
        view.set_report(make_report(photos=photos))

        camera_title = dict(GROUP_KINDS)["camera"]
        card = _cards_by_title(view)[camera_title]
        camera_card_rows = card.findChildren(GroupRow)
        assert len(camera_card_rows) == MAX_ROWS

        if with_unspecified:
            assert all(row.group.key is not None for row in camera_card_rows[:-1])
            assert camera_card_rows[-1].group.key is None
            assert camera_card_rows[-1].group.label == UNSPECIFIED_LABEL
        else:
            assert all(row.group.key is not None for row in camera_card_rows)

        direct_texts = [lbl.text() for lbl in _card_direct_labels(card)]
        assert f"{known_count} groupes" in direct_texts
        assert expected_summary in direct_texts

    def test_set_report_replaces_previous_content(self, qtbot) -> None:
        view = ProfileView()
        qtbot.addWidget(view)
        view.set_report(
            make_report(
                photos=(
                    make_photo(
                        "old.jpg",
                        camera_make="Canon",
                        camera_model="EOS R5",
                        datetime_original=datetime(2024, 5, 16, 10, 0),
                    ),
                ),
                findings=(make_finding("capture_span", Severity.INFORMATION, (), message="Ancienne plage"),),
            )
        )
        assert "Acquisition et exposition" in _cards_by_title(view)

        view.set_report(
            make_report(
                photos=(
                    make_photo("new1.jpg", camera_model="Nikon Z7"),
                    make_photo("new2.jpg", camera_model="Nikon Z7"),
                )
            )
        )

        cards = _cards_by_title(view)
        assert "Acquisition et exposition" not in cards
        content = "\n".join(texts(view))
        assert "2 photographies" in content
        assert "Nikon Z7" in content
        assert "Canon EOS R5" not in content
        assert "Ancienne plage" not in content

    def test_clear_returns_to_invitation(self, qtbot) -> None:
        view = ProfileView()
        qtbot.addWidget(view)
        view.set_report(make_report(photos=(make_photo("a.jpg"),)))
        view.clear()
        assert any("Lancez une analyse" in text for text in texts(view))
        assert not view.findChildren(GroupRow)
        assert _cards_by_title(view) == {}
        holder = view.widget()
        assert holder is not None
        assert holder.findChild(QLabel, "profileTitle") is None

    def test_explicit_groups_are_used_and_focal_rounding_forwarded(
        self, qtbot, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        photos = (
            make_photo("a.jpg", focal_length_mm=24.2),
            make_photo("b.jpg", focal_length_mm=24.8),
        )
        report = make_report(photos=photos)
        view = ProfileView()
        qtbot.addWidget(view)

        calls: list[tuple[tuple, float]] = []
        real_build_groups = build_groups

        def spy_build_groups(passed_photos, focal_rounding_mm):
            calls.append((tuple(passed_photos), focal_rounding_mm))
            return real_build_groups(passed_photos, focal_rounding_mm)

        monkeypatch.setattr("gui.profile_view.build_groups", spy_build_groups)
        view.set_report(report, focal_rounding_mm=5.0)
        assert calls == [(report.photos, 5.0)]

        # Quand ``groups`` est fourni, ``build_groups`` n'est pas rappelé.
        groups = real_build_groups(photos)
        monkeypatch.setattr(
            "gui.profile_view.build_groups",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                AssertionError("build_groups ne doit pas être rappelé")
            ),
        )
        view.set_report(report, focal_rounding_mm=99.0, groups={**groups, "camera": ()})

        camera_title = dict(GROUP_KINDS)["camera"]
        camera_card = _cards_by_title(view)[camera_title]
        assert camera_card.findChildren(GroupRow) == []
        assert "aucune donnée" in [lbl.text() for lbl in _card_direct_labels(camera_card)]