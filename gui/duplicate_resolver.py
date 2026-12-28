"""Dialogue de confirmation et application du plan de doublons."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtWidgets import QMessageBox, QWidget

from core.models import PhotoStatus

if TYPE_CHECKING:
    from core.decisions import DecisionStore
    from core.duplicates import DuplicatePlan
    from gui.results_view import PhotoFilterProxy, PhotoTableModel


def confirm_duplicate_plan(parent: QWidget | None, plan: DuplicatePlan) -> bool:
    """Demande confirmation avant de rejeter les copies des doublons exacts."""
    if not plan.groups:
        return False
    text = (
        f"{plan.group_count} groupe(s) de doublons binaires exacts détecté(s) "
        f"({plan.file_count} fichier(s), {plan.copy_count} copie(s) à rejeter).\n\n"
        "Rejeter les copies et ne conserver qu'une photographie par groupe "
        "(recommandé) ?\n\n"
        "Original proposé : nom sans marqueur de copie, puis chemin le plus "
        "court, puis fichier le plus ancien.\n\n"
        "Les copies seront marquées rejetées maintenant ; elles ne seront "
        "déplacées vers _Rejected/ qu'après application des rejets dans "
        "l'espace «3. Appliquer les rejets et renommer »."
    )
    answer = QMessageBox.question(
        parent,
        "Doublons binaires exacts",
        text,
        QMessageBox.Yes | QMessageBox.No,
        QMessageBox.No,
    )
    return answer == QMessageBox.Yes


def apply_duplicate_plan(
    plan: DuplicatePlan,
    store: DecisionStore,
    model: PhotoTableModel,
    proxy: PhotoFilterProxy,
) -> None:
    """Applique le plan de résolution des doublons sur store, modèle et proxy."""
    if not plan.groups:
        return
    for group in plan.groups:
        copies = list(group.copies)
        store.set_status([group.keeper], PhotoStatus.KEPT)
        store.set_status(copies, PhotoStatus.REJECTED)
        model.set_status_codes({
            group.keeper: PhotoStatus.KEPT.value,
            **{path: PhotoStatus.REJECTED.value for path in copies},
        })
    if plan.resolved:
        proxy.set_hidden_paths(plan.rejected)