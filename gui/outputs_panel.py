"""Espace 4 — Rapports et édition métadonnées : conteneur des 2 panneaux.

Sans en-tête ni texte explicatif : panneau des exports en lecture seule
(rapport HTML/JSON/CSV) puis panneau Confidentialité / Édition EXIF (export
GPS lecture seule et suppressions irréversibles séparées dans ``ExifPanel``).
"""
from __future__ import annotations

from PySide6.QtWidgets import (
    QFrame,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)


class OutputsPanel(QWidget):
    """Conteneur défilable localement des panneaux Exports et EXIF."""

    def __init__(
        self,
        report_panel: QWidget,
        exif_panel: QWidget,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("outputsPanel")
        self.report_panel = report_panel
        self.exif_panel = exif_panel

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Défilement local au seul espace Sorties & Outils (pas de scroll global).
        self.scroll_area = QScrollArea(self)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.NoFrame)
        root.addWidget(self.scroll_area)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        # Espace sombre entre les blocs A et B aligné sur preparation_space : 10 px + 30 %.
        content_layout.setSpacing(13)

        self.exports_block = self._make_block(report_panel)
        self.exif_block = self._make_block(exif_panel)
        content_layout.addWidget(self.exports_block)
        content_layout.addWidget(self.exif_block)
        content_layout.addStretch(1)
        self.scroll_area.setWidget(content)

        self.blocks: tuple[QFrame, ...] = (
            self.exports_block,
            self.exif_block,
        )

    @staticmethod
    def _make_block(panel: QWidget) -> QFrame:
        """Enveloppe transparente sans titre ni texte explicatif."""
        frame = QFrame()
        frame.setObjectName("outputsBlock")
        frame.setStyleSheet(
            "QFrame#outputsBlock { border: none; background: transparent; }"
        )
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(panel)
        return frame
