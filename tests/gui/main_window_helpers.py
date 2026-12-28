"""Helpers partagés des tests de contrats de ``MainWindow`` (non collectés)."""

from __future__ import annotations

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent


def _install_complete_report(window, report) -> None:
    """Simule la réception d'un rapport complet sans modale de doublons."""
    window._analysis_finished(report)


def _click_widget_via_window(win, widget) -> None:
    """Clic synthétique au niveau ``QWindow`` : filtre fenêtre puis widget cible."""
    window = win.windowHandle()
    assert window is not None
    pos = widget.mapTo(win, QPoint(widget.width() // 2, widget.height() // 2))
    local = QPointF(pos)
    global_pos = QPointF(window.mapToGlobal(pos))
    for event_type, buttons in (
        (QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton),
        (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton),
    ):
        event = QMouseEvent(
            event_type,
            local,
            local,
            global_pos,
            Qt.MouseButton.LeftButton,
            buttons,
            Qt.KeyboardModifier.NoModifier,
        )
        QCoreApplication.sendEvent(window, event)
