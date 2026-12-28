"""Vue « Profil dataset » : le dataset en une page.

Les constats qui décrivent le dataset entier (appareils mixtes, focales
variables, formats mêlés…) ne sont pas des anomalies de photographie : on les
lit ici une seule fois, au lieu de les retrouver sur chaque photo. Les groupes
(appareils, objectifs, focales, dimensions, orientations, formats, balance des
blancs, GPS) sont cliquables : un clic émet ``group_requested`` et la fenêtre
principale filtre le tableau sur ce groupe (voir ``rules.profile.group_key``).
"""

from __future__ import annotations

from collections.abc import Sequence
from html import escape as html_escape
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPalette
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from core.models import SEVERITY_LABELS, SEVERITY_ORDER, DatasetReport, Finding
from core.time_range import format_time_sessions
from gui.photo_detail import MUTED_COLOR, SEVERITY_COLORS
from rules.catalog import RuleCategory, rule_category
from rules.messages import fr_aperture, fr_number, fr_percent, fr_shutter
from rules.profile import (
    DEFAULT_FOCAL_ROUNDING_MM,
    GROUP_KINDS,
    ProfileGroup,
    build_groups,
)

#: Nombre maximal de lignes affichées par critère (le reste est résumé).
MAX_ROWS = 10

_SEVERITY_COLORS = SEVERITY_COLORS
_MUTED = MUTED_COLOR

_STYLE = """
QFrame#profileCard { border: 1px solid rgba(140, 150, 170, 70); border-radius: 8px; }
QLabel#profileTitle { font-size: 18px; font-weight: 600; }
QLabel#profileSectionTitle { font-weight: 600; }
"""


def _muted(text: str, *, italic: bool = False, wrap: bool = True) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(wrap)
    style = f"color: {_MUTED};"
    if italic:
        style += " font-style: italic;"
    label.setStyleSheet(style)
    return label


class GroupRow(QFrame):
    """Ligne cliquable : libellé, effectif, part et barre de proportion."""

    clicked = Signal()

    def __init__(self, group: ProfileGroup, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.group = group
        self._hover = False
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(
            f"{html_escape(str(group.label), quote=False)}\n"
            "Cliquer pour filtrer le tableau sur ce groupe"
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 4)
        name = QLabel(group.label)
        name.setTextFormat(Qt.PlainText)
        # Ignored : un libellé long est tronqué au lieu d'élargir toute la vue.
        name.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        name.setAttribute(Qt.WA_TransparentForMouseEvents)
        # Fond transparent : sinon une feuille de style globale
        # (QWidget { background }) masque la barre de proportion peinte par
        # la ligne.
        name.setStyleSheet("background: transparent;")
        figures = QLabel(f"{group.count} \u00b7 {fr_percent(group.share)}")
        figures.setTextFormat(Qt.PlainText)
        figures.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        figures.setStyleSheet(f"color: {_MUTED}; background: transparent;")
        figures.setAttribute(Qt.WA_TransparentForMouseEvents)
        layout.addWidget(name, 1)
        layout.addWidget(figures)

    def enterEvent(self, event) -> None:  # noqa: N802 — API Qt
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        # Barre de proportion derrière le texte (les QLabel enfants se
        # peignent après).
        color = QColor(self.palette().color(QPalette.Highlight))
        color.setAlpha(95 if self._hover else 55)
        width = max(2, int(self.width() * min(1.0, self.group.share)))
        painter = QPainter(self)
        painter.fillRect(0, 0, width, self.height(), color)
        painter.end()


class ProfileView(QScrollArea):
    """Émet ``group_requested(critère, clé, libellé)`` au clic d'une ligne."""

    group_requested = Signal(str, object, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.NoFrame)
        self.setStyleSheet(_STYLE)
        self.clear()

    def clear(self) -> None:
        """Vue vide (avant la première analyse ou pendant une analyse)."""
        holder = QWidget()
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.addWidget(_muted("Lancez une analyse pour afficher le profil du dataset."))
        layout.addStretch(1)
        self.setWidget(holder)

    def set_report(
        self,
        report: DatasetReport,
        focal_rounding_mm: float = DEFAULT_FOCAL_ROUNDING_MM,
        groups: dict[str, tuple[ProfileGroup, ...]] | None = None,
    ) -> None:
        """``groups`` : résultat déjà calculé de ``build_groups`` (évite de le
        refaire ; ``focal_rounding_mm`` est alors ignoré).
        """
        photos = report.photos
        if groups is None:
            groups = build_groups(photos, focal_rounding_mm)
        profile_findings = [
            f for f in report.findings if rule_category(f.rule_id) is RuleCategory.PROFILE
        ]
        holder = QWidget()
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(24, 20, 24, 24)
        layout.setSpacing(14)

        title = QLabel("Profil dataset")
        title.setTextFormat(Qt.PlainText)
        title.setObjectName("profileTitle")
        layout.addWidget(title)
        layout.addWidget(
            _muted(f"{len(photos)} photographies \u2014 cliquez sur un groupe pour filtrer le tableau.")
        )

        layout.addWidget(self._attention_card(profile_findings))

        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(14)
        for index, (kind, kind_title) in enumerate(GROUP_KINDS):
            grid.addWidget(self._group_card(kind_title, groups.get(kind, ())), index // 2, index % 2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)

        acquisition = self._acquisition_card(
            profile_findings, format_time_sessions(photos)
        )
        if acquisition is not None:
            layout.addWidget(acquisition)
        layout.addStretch(1)
        self.setWidget(holder)

    @staticmethod
    def _card(title: str, subtitle: str = "") -> tuple[QFrame, QVBoxLayout]:
        card = QFrame()
        card.setObjectName("profileCard")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(4)
        head = QHBoxLayout()
        name = QLabel(title)
        name.setTextFormat(Qt.PlainText)
        name.setObjectName("profileSectionTitle")
        head.addWidget(name)
        if subtitle:
            head.addWidget(_muted(subtitle, wrap=False))
        head.addStretch(1)
        layout.addLayout(head)
        return card, layout

    def _attention_card(self, profile_findings: Sequence[Finding]) -> QFrame:
        """Constats de profil à vérifier : ceux qui ont une recommandation."""
        card, layout = self._card("Points d'attention du dataset")
        notable = sorted(
            (f for f in profile_findings if f.recommendation),
            key=lambda f: SEVERITY_ORDER.index(f.severity.value),
        )
        if not notable:
            layout.addWidget(
                _muted("Aucun point d'attention : le dataset est homogène sur ces critères.")
            )
            return card
        for finding in notable:
            row = QHBoxLayout()
            row.setSpacing(10)
            pill = QLabel(SEVERITY_LABELS.get(finding.severity.value, finding.severity.value))
            pill.setTextFormat(Qt.PlainText)
            color = _SEVERITY_COLORS.get(finding.severity.value, _MUTED)
            pill.setStyleSheet(
                f"background: {color}; color: #111; border-radius: 9px; padding: 1px 9px;"
                " font-weight: 600;"
            )
            pill.setAlignment(Qt.AlignCenter)
            pill.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            texts = QVBoxLayout()
            texts.setSpacing(0)
            message = QLabel(finding.message)
            message.setTextFormat(Qt.PlainText)
            message.setWordWrap(True)
            texts.addWidget(message)
            texts.addWidget(_muted(finding.recommendation, italic=True))
            row.addWidget(pill, 0, Qt.AlignTop)
            row.addLayout(texts, 1)
            layout.addLayout(row)
        return card

    def _group_card(self, title: str, groups: Sequence[ProfileGroup]) -> QFrame:
        known = sum(1 for g in groups if g.key is not None)
        subtitle = f"{known} groupe{'s' if known > 1 else ''}" if known else "aucune donnée"
        card, layout = self._card(title, subtitle)
        shown, hidden = list(groups[:MAX_ROWS]), list(groups[MAX_ROWS:])
        if hidden and groups[-1].key is None:
            # « Non renseigné » reste toujours visible, même si la liste est
            # tronquée.
            shown = list(groups[: MAX_ROWS - 1]) + [groups[-1]]
            hidden = list(groups[MAX_ROWS - 1 : -1])
        for group in shown:
            row = GroupRow(group)
            row.clicked.connect(lambda g=group: self.group_requested.emit(g.kind, g.key, g.label))
            layout.addWidget(row)
        if hidden:
            layout.addWidget(_muted(f"+ {len(hidden)} autre{'s' if len(hidden) > 1 else ''} groupe"
                                    f"{'s' if len(hidden) > 1 else ''}"))
        layout.addStretch(1)
        return card

    def _acquisition_card(
        self,
        profile_findings: Sequence[Finding],
        time_lines: Sequence[str] = (),
    ) -> QFrame | None:
        """Sessions temporelles, régularité, exposition, fichiers ignorés."""
        by_rule: dict[str, list[Finding]] = {}
        for finding in profile_findings:
            # Un constat avec recommandation figure déjà dans
            # « Points d'attention » : ne pas le répéter ici.
            if not finding.recommendation:
                by_rule.setdefault(finding.rule_id, []).append(finding)
        rendered: list[tuple[str, bool]] = [
            (line, True) for line in time_lines
        ]
        rendered.extend(
            (finding.message, False)
            for finding in by_rule.get("time_regularity", ())
        )
        for finding in by_rule.get("exposure_distribution", ()):
            rendered.extend(
                (line, False) for line in self._exposure_lines(finding.details)
            )
        rendered.extend(
            (finding.message, False)
            for finding in by_rule.get("ignored_files", ())
        )
        if not rendered:
            return None
        card, layout = self._card("Acquisition et exposition")
        for text, rich in rendered:
            label = QLabel(text)
            label.setTextFormat(Qt.RichText if rich else Qt.PlainText)
            label.setWordWrap(True)
            layout.addWidget(label)
        return card

    @staticmethod
    def _exposure_lines(details: Any) -> list[str]:
        """« ISO : min 100 · médiane 200 · max 6400 » pour chaque paramètre
        présent.
        """

        def span(name: str, entry: Any, fmt) -> str | None:
            if not entry:
                return None
            return (
                f"{name} : min {fmt(entry['min'])} \u00b7 médiane {fmt(entry['median'])}"
                f" \u00b7 max {fmt(entry['max'])}"
            )

        lines = [
            span("ISO", details.get("iso"), lambda v: fr_number(v, 0)),
            span("Ouverture", details.get("aperture"), fr_aperture),
            span("Vitesse", details.get("exposure_time"), fr_shutter),
        ]
        return [line for line in lines if line]
