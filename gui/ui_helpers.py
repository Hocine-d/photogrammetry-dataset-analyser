"""Aides d'interface partagées entre les panneaux PySide6."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QModelIndex, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QGroupBox,
    QLabel,
    QLayout,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionComboBox,
    QStyleOptionViewItem,
    QStylePainter,
    QWidget,
)

from gui import ACCENT, TEXT

_CHECK_ICON_PATH = Path(__file__).resolve().parents[1] / "resources" / "check.svg"

# Listes déroulantes compactes (Carte GPS, Frise) : le champ fermé et la popup
# partagent la largeur du libellé le plus long plus ``_COMBO_POPUP_MARGIN``
# (plafonnée à ``_COMBO_POPUP_MAX_WIDTH``).
_COMBO_POPUP_MARGIN = 24
_COMBO_POPUP_MAX_WIDTH = 420
_POPUP_TEXT_PADDING_H = 6
_POPUP_ROW_PADDING_V = 8
_POPUP_SELECTED_BG = QColor(ACCENT)
_POPUP_HOVER_BG = QColor("#262b35")
_POPUP_SELECTED_TEXT = QColor("#ffffff")
_POPUP_TEXT = QColor(TEXT)
# Feuille de style locale du champ fermé : même retrait gauche que le texte de
# la popup (6 px + bordure 1 px) et aucune place réservée à la flèche (la
# feuille de style globale n'en dessine pas), pour que le champ ait la même
# largeur que la popup.
_COMPACT_COMBO_QSS = (
    "QComboBox { padding: 6px 0px 6px 6px; }"
    "QComboBox::drop-down { width: 0px; }"
)


class IdleTextComboBox(QComboBox):
    """QComboBox affichant un libellé court au repos sans modifier ses items.

    Le premier item garde son texte complet dans le popup (« Règle : tous ») ;
    seul le champ fermé montre ``idle_text`` tant que l'index courant vaut 0.
    Si le texte dépasse la place disponible, il est élidé à droite (« … »)
    uniquement dans le champ fermé ; le popup n'est pas modifié.
    """

    def __init__(self, idle_text: str, parent=None) -> None:
        super().__init__(parent)
        self._idle_text = idle_text

    def displayed_text(self) -> str:
        """Texte affiché dans le champ fermé (avant élision éventuelle)."""
        if self.currentIndex() == 0 and self._idle_text:
            return self._idle_text
        return self.currentText()

    def edit_text_rect(self) -> QRect:
        """Zone de texte du champ fermé, fournie par le style courant."""
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        return self.style().subControlRect(
            QStyle.ComplexControl.CC_ComboBox,
            option,
            QStyle.SubControl.SC_ComboBoxEditField,
            self,
        )

    def painted_text(self) -> str:
        """Texte réellement peint, élidé à droite si la place manque."""
        text = self.displayed_text()
        width = max(0, self.edit_text_rect().width() - 2)
        return self.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, width)

    def paintEvent(self, event) -> None:  # noqa: N802 (API Qt)
        painter = QStylePainter(self)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        option.currentText = self.painted_text()
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, option)
        painter.drawControl(QStyle.ControlElement.CE_ComboBoxLabel, option)


class _CompactPopupItemDelegate(QStyledItemDelegate):
    """Peint chaque ligne de popup avec le même retrait de texte.

    Le style natif décale légèrement le texte de la ligne sélectionnée par
    rapport aux autres lignes ; le fond et le texte sont donc peints ici avec
    des marges identiques pour toutes les lignes (survol et sélection gardent
    leurs couleurs de la feuille de style).
    """

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        hovered = bool(opt.state & QStyle.StateFlag.State_MouseOver)
        painter.save()
        if selected:
            painter.fillRect(opt.rect, _POPUP_SELECTED_BG)
        elif hovered:
            painter.fillRect(opt.rect, _POPUP_HOVER_BG)
        text_rect = opt.rect.adjusted(
            _POPUP_TEXT_PADDING_H, 0, -_POPUP_TEXT_PADDING_H, 0
        )
        text = opt.fontMetrics.elidedText(
            opt.text, Qt.ElideRight, max(0, text_rect.width())
        )
        painter.setFont(opt.font)
        painter.setPen(_POPUP_SELECTED_TEXT if selected else _POPUP_TEXT)
        painter.drawText(text_rect, Qt.AlignLeft | Qt.AlignVCenter, text)
        painter.restore()

    def sizeHint(
        self, option: QStyleOptionViewItem, index: QModelIndex
    ) -> QSize:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        width = (
            opt.fontMetrics.horizontalAdvance(opt.text) + 2 * _POPUP_TEXT_PADDING_H
        )
        height = opt.fontMetrics.height() + _POPUP_ROW_PADDING_V
        return QSize(width, height)


class _CompactPopupComboBox(QComboBox):
    """Liste déroulante compacte : le champ fermé et la popup ont la même largeur.

    Qt dimensionne la popup sur la largeur du champ fermé, qui inclut la place
    de la flèche et les marges : les libellés laissent alors un vide à droite.
    Ici, le champ fermé (``sizeHint()``/``minimumSizeHint()``) et la popup
    partagent la largeur du libellé le plus long plus ``_COMBO_POPUP_MARGIN``
    (plafonnée à ``_COMBO_POPUP_MAX_WIDTH``) ; le texte du champ est aligné à
    gauche sur celui des items et les libellés trop longs sont élidés par la
    vue. Les lignes sont peintes par ``_CompactPopupItemDelegate`` pour que la
    ligne sélectionnée ait le même retrait de texte que les autres.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setStyleSheet(_COMPACT_COMBO_QSS)
        self._popup_delegate = _CompactPopupItemDelegate(self)
        self.view().setItemDelegate(self._popup_delegate)

    def _content_width(self) -> int:
        self.ensurePolished()
        metrics = QFontMetrics(self.font())
        widest = max(
            (metrics.horizontalAdvance(self.itemText(i)) for i in range(self.count())),
            default=0,
        )
        if not widest:
            return 0
        return min(widest + _COMBO_POPUP_MARGIN, _COMBO_POPUP_MAX_WIDTH)

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        width = self._content_width()
        return QSize(width, hint.height()) if width else hint

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        width = self._content_width()
        return QSize(width, hint.height()) if width else hint

    def showPopup(self) -> None:
        view = self.view()
        view.setItemDelegate(self._popup_delegate)
        width = self._content_width()
        if width:
            view.window().setFixedWidth(width)
        super().showPopup()


class ClickableLabel(QLabel):
    """QLabel cliquable, sans lien HTML ni changement d'apparence."""

    clicked = Signal()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 (API Qt)
        if (
            event.button() == Qt.LeftButton
            and self.rect().contains(event.position().toPoint())
        ):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class WrappingLabel(QLabel):
    """QLabel à retour à la ligne dont la hauteur minimale suit la largeur.

    Un ``QLabel`` avec ``wordWrap=True`` a un ``minimumSizeHint()`` d'une ligne :
    sans hauteur minimale explicite, un layout contraint peut le comprimer et
    rogner les lignes suivantes. On cale donc sa hauteur minimale sur
    ``heightForWidth()`` à chaque changement de largeur, d'affichage ou de texte.
    """

    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__(text, parent)
        self.setWordWrap(True)

    def _sync_minimum_height(self) -> None:
        if not self.isVisible() or self.width() <= 0:
            return
        needed = self.heightForWidth(self.width())
        if needed > 0 and self.minimumHeight() != needed:
            self.setMinimumHeight(needed)

    def resizeEvent(self, event) -> None:  # noqa: N802 (API Qt)
        super().resizeEvent(event)
        self._sync_minimum_height()

    def showEvent(self, event) -> None:  # noqa: N802 (API Qt)
        super().showEvent(event)
        self._sync_minimum_height()

    def setText(self, text: str) -> None:  # noqa: N802 (API Qt)
        super().setText(text)
        self._sync_minimum_height()


class ClickableWrappingLabel(ClickableLabel):
    """Label cliquable à retour à la ligne dont la hauteur suit la largeur.

    Utilisé dans les zones de bilan défilantes : la hauteur est fixée à
    ``heightForWidth()`` pour que le contenu du ``QScrollArea`` mesure la hauteur
    réellement occupée par le texte, sans vide ni barre de défilement inutile.
    """

    height_changed = Signal(int)

    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__(text, parent)
        self.setWordWrap(True)

    def _sync_height(self) -> None:
        if not self.isVisible() or self.width() <= 0:
            return
        needed = self.heightForWidth(self.width())
        if needed > 0 and (
            self.minimumHeight() != needed or self.maximumHeight() != needed
        ):
            self.setFixedHeight(needed)
            self.height_changed.emit(needed)

    def sizeHint(self) -> QSize:  # noqa: N802 (API Qt)
        hint = super().sizeHint()
        if self.width() > 0:
            needed = self.heightForWidth(self.width())
            if needed > 0:
                return QSize(hint.width(), needed)
        return hint

    def resizeEvent(self, event) -> None:  # noqa: N802 (API Qt)
        super().resizeEvent(event)
        self._sync_height()

    def showEvent(self, event) -> None:  # noqa: N802 (API Qt)
        super().showEvent(event)
        self._sync_height()

    def setText(self, text: str) -> None:  # noqa: N802 (API Qt)
        super().setText(text)
        self._sync_height()


def make_group(layout: QLayout, title: str) -> QGroupBox:
    """Crée un QGroupBox titré et l'ajoute à ``layout``."""
    box = QGroupBox(title)
    layout.addWidget(box)
    return box


def accent(button: QPushButton) -> QPushButton:
    """Marque ``button`` comme action principale (accent)."""
    button.setProperty("accent", True)
    return button


def set_button_accent(button: QPushButton, accented: bool) -> None:
    """Active ou retire la propriété ``accent`` en repolissant le style Qt."""
    if bool(button.property("accent")) == accented:
        return
    button.setProperty("accent", True if accented else None)
    style = button.style()
    if style is not None:
        style.unpolish(button)
        style.polish(button)
    button.update()


def danger(button: QPushButton) -> QPushButton:
    """Marque ``button`` comme action destructive (danger)."""
    button.setProperty("danger", True)
    return button


def set_neutral_checkbox_style(checkbox: QCheckBox, object_name: str) -> None:
    """Indicateur neutre avec coche verte, au lieu du fond rouge global coché."""
    checkbox.setObjectName(object_name)
    checkbox.setStyleSheet(
        f"""
QCheckBox#{object_name}::indicator {{
    width: 18px; height: 18px; border-radius: 5px;
    border: 1px solid #3a4150; background: #12141a;
}}
QCheckBox#{object_name}::indicator:checked {{
    background: #12141a; border-color: #3a4150;
    image: url("{_CHECK_ICON_PATH.as_posix()}");
}}
QCheckBox#{object_name}::indicator:disabled {{
    background: #1b1e24; border-color: #232730;
}}
"""
    )


def enlarge_primary(button: QPushButton) -> None:
    """Agrandit un bouton primaire (hauteur 40 px, gras, curseur main)."""
    button.setMinimumHeight(40)
    button.setMinimumWidth(132)
    font = button.font()
    if font.pointSize() > 0:
        font.setPointSize(font.pointSize() + 1)
    elif font.pixelSize() > 0:
        font.setPixelSize(font.pixelSize() + 2)
    font.setBold(True)
    button.setFont(font)
    button.setCursor(Qt.PointingHandCursor)