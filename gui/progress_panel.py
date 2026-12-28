"""Panneau éphémère de progression d'analyse (espace Analyse et vue globale)."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)


class ProgressPanel(QGroupBox):
    """Panneau de progression de l'analyse (espace Analyse et vue globale)."""

    cancel_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__("Analyse en cours", parent)
        self._analysis_photo_count = 0
        self.hide()

        layout = QVBoxLayout(self)
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(False)
        layout.addWidget(self.progress_bar)

        row = QHBoxLayout()
        self.progress_label = QLabel("—")
        self.stage_label = QLabel("")
        self.stage_label.setStyleSheet("color: #9aa3b2;")
        self.cancel_button = QPushButton("Annuler")
        self.cancel_button.clicked.connect(self.cancel_requested.emit)
        row.addWidget(self.progress_label, 1)
        row.addWidget(self.stage_label, 2)
        row.addWidget(self.cancel_button)
        layout.addLayout(row)

    @property
    def analysis_photo_count(self) -> int:
        return self._analysis_photo_count

    @analysis_photo_count.setter
    def analysis_photo_count(self, value: int) -> None:
        self._analysis_photo_count = value

    def begin(self, stage: str = "", photo_count: int | None = None) -> None:
        """Affiche le panneau réinitialisé à ``0 %``."""
        if photo_count is not None:
            self._analysis_photo_count = photo_count
        self.show()
        self.progress_bar.setValue(0)
        self.progress_label.setText("0 %")
        self.stage_label.setText(stage)

    def set_analysis_progress(
        self, done: int, total: int, label: str | None = None
    ) -> None:
        """Affiche la progression d'analyse en pourcentage global.

        Le moteur compte 3, 4 ou 5 unités de travail par photographie, pas en
        photos : empreinte, EXIF et Pillow (3), plus la détection des doublons
        si ``analysis.detect_exact_duplicates`` est vrai (4 par défaut), plus
        le SHA-256 complet si ``preparation.compute_full_sha256`` est vrai
        (5 au maximum).
        """
        total = max(total, 1)
        done = max(0, min(done, total))
        self.progress_bar.setMaximum(total)
        self.progress_bar.setValue(done)
        percent = done * 100 // total
        count = self._analysis_photo_count
        suffix = f" — {count} fichier(s)" if count else ""
        self.progress_label.setText(f"{percent} %{suffix}")
        if label:
            self.stage_label.setText(label)

    def set_progress(
        self, done: int, total: int, label: str | None = None
    ) -> None:
        """Affiche une progression en ``done / total``."""
        self.progress_bar.setMaximum(max(total, 1))
        self.progress_bar.setValue(done)
        self.progress_label.setText(str(done) + " / " + str(total))
        if label:
            self.stage_label.setText(label)

    def set_stage(self, label: str) -> None:
        """Met à jour le libellé d'étape courant."""
        self.stage_label.setText(label)