"""Interface graphique PySide6 — thème sombre moderne.

Le paquet expose la feuille de style commune (``APP_STYLESHEET``) et
``apply_theme(app)`` (optionnel : MainWindow applique aussi le style
lui-même). Les modules conservent strictement la même API publique que
la version d'origine : mêmes classes, attributs et signaux.
"""
from __future__ import annotations

# --- DÉFINITION DES COULEURS ---
ACCENT = "#3b82f6"
ACCENT_SOFT = "#8ab4ff"
BG = "#15171c"
CARD = "#1d2027"
BORDER = "#2a2e38"
TEXT = "#e8eaf0"
MUTED = "#9aa3b2"
DANGER = "#ef4444"
SUCCESS = "#22c55e"
WARNING = "#f59e0b"

# --- FEUILLE DE STYLE ---
APP_STYLESHEET = f"""
QWidget {{
    background: {BG}; color: {TEXT};
    font-family: "Segoe UI", "Inter", "Cantarell", sans-serif; font-size: 10pt;
}}
QMainWindow, QDialog {{ background: {BG}; }}
QLabel, QCheckBox {{ background: transparent; border: none; }}
QScrollArea {{ border: none; }}
QToolTip {{ background: {CARD}; color: {TEXT}; border: 1px solid {BORDER}; padding: 4px; }}

QLabel#headerTitle {{ font-size: 15pt; font-weight: 700; color: #ffffff; }}
QLabel#headerSubtitle {{ color: {MUTED}; }}
QLabel#banner {{
    background: #3a2c14; color: #fbbf24;
    border: 1px solid #6b4e16; border-radius: 8px; padding: 8px;
}}
QLabel#detailPanel {{
    background: {CARD}; border: 1px solid {BORDER};
    border-radius: 10px; padding: 10px;
}}

QGroupBox {{
    background: {CARD}; border: 1px solid {BORDER}; border-radius: 12px;
    margin-top: 14px; padding: 14px; font-weight: 600;
}}
QGroupBox::title {{
    subcontrol-origin: margin; left: 14px; padding: 0 6px; color: {ACCENT_SOFT};
}}
QGroupBox#resultsPanel {{ margin-top: 12px; padding: 10px 14px; }}

QPushButton {{
    background: #262b35; border: 1px solid #333a47;
    border-radius: 8px; padding: 7px 14px;
}}
QPushButton:hover {{ background: #2e3440; }}
QPushButton:pressed {{ background: #22262e; }}
QPushButton:disabled {{ color: #6b7280; background: #1b1e24; border-color: #232730; }}
QPushButton:checked {{ background: #24406e; border-color: {ACCENT}; color: #ffffff; }}
QPushButton[filterActive="true"] {{ color: #ffffff; font-weight: 600; }}
QPushButton[accent="true"] {{
    background: {ACCENT}; border: none; color: #ffffff; font-weight: 600;
}}
QPushButton[accent="true"]:hover {{ background: #2f74e8; }}
QPushButton[accent="true"]:disabled {{ background: #24314a; color: #7d8aa5; }}
QPushButton[danger="true"] {{ background: #3a1d22; border: 1px solid #7f1d1d; color: #fca5a5; }}
QPushButton[danger="true"]:hover {{ background: #4c2228; }}

QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background: #12141a; border: 1px solid {BORDER};
    border-radius: 8px; padding: 6px 8px; selection-background-color: {ACCENT};
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border-color: {ACCENT};
}}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled {{
    background: #1b1e24; color: #6b7280; border-color: #232730;
}}
QComboBox::drop-down {{ border: none; width: 22px; }}
QComboBox QAbstractItemView {{
    background: {CARD}; border: 1px solid {BORDER}; border-radius: 0px;
    selection-background-color: {ACCENT}; selection-color: #ffffff;
}}

QProgressBar {{
    background: #12141a; border: 1px solid {BORDER}; border-radius: 8px;
    min-height: 14px; text-align: center; color: {TEXT};
}}
QProgressBar::chunk {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                                stop:0 {ACCENT}, stop:1 #2dd4bf);
    border-radius: 7px;
}}

QTableView, QListView {{
    background: #171a20; alternate-background-color: #1b1f26;
    border: 1px solid #262b35; border-radius: 10px;
    selection-background-color: #24406e; selection-color: #ffffff;
}}
QTableView {{ gridline-color: #262b35; }}
QHeaderView::section {{
    background: {CARD}; color: {MUTED}; border: none;
    border-bottom: 1px solid {BORDER}; padding: 6px;
}}
QTableView::indicator, QCheckBox::indicator {{
    width: 18px; height: 18px; border-radius: 5px;
    border: 1px solid #3a4150; background: #12141a;
}}
QTableView::indicator:checked, QCheckBox::indicator:checked {{
    background: {DANGER}; border-color: {DANGER};
}}
QTableView::indicator:disabled, QCheckBox::indicator:disabled {{
    background: #1b1e24; border-color: #232730;
}}

QFrame#statCard {{ background: {CARD}; border: 1px solid {BORDER}; border-radius: 12px; }}
QFrame#statCard QLabel {{ background: transparent; border: none; }}
QLabel#statCaption {{ color: {MUTED}; font-size: 8.5pt; }}
QLabel[statValue="true"] {{ font-size: 12pt; font-weight: 700; color: #ffffff; }}

QPushButton#stepButton {{
    text-align: left; padding: 8px 30px 8px 12px; border-radius: 8px;
    background: #1b1e24; border: 1px solid #262b35; color: {MUTED};
}}
QPushButton#stepButton:hover {{ background: #232833; color: {TEXT}; }}
QPushButton#stepButton:checked {{
    background: #24406e; border-color: {ACCENT}; color: #ffffff; font-weight: 600;
}}
QPushButton#stepButton[stepState="locked"] {{ color: #6b7280; background: #171a20; }}
QPushButton#stepButton[stepState="done"] {{ border-color: {SUCCESS}; }}
QPushButton#stepButton[stepState="warning"] {{ border-color: {WARNING}; color: #fbbf24; }}
QPushButton#stepButton[stepState="stale"] {{ border-color: {DANGER}; color: #fca5a5; }}

QSplitter#detailSplitter::handle {{ background: #2a2e38; border-radius: 3px; }}
QSplitter#detailSplitter::handle:hover {{ background: {ACCENT}; }}
QSplitter#detailSplitter::handle:pressed {{ background: {ACCENT_SOFT}; }}
QPushButton#detailToggleButton {{
    background: transparent; border: none; border-radius: 4px; padding: 0px;
}}
QPushButton#detailToggleButton:hover {{ background: #232833; }}
QPushButton#detailToggleButton:pressed {{ background: #2e3440; }}

QTabWidget::pane {{ border: 1px solid {BORDER}; border-radius: 10px; top: -1px; }}
QTabBar::tab {{ background: transparent; color: {MUTED}; padding: 8px 16px; }}
QTabBar::tab:selected {{ color: #ffffff; border-bottom: 2px solid {ACCENT}; }}

QStatusBar {{ background: #12141a; color: {MUTED}; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: #333a47; border-radius: 5px; min-height: 30px; }}
QScrollBar::handle:vertical:hover {{ background: #3f4756; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle:horizontal {{ background: #333a47; border-radius: 5px; min-width: 30px; }}
"""
CONTEXT_MENU_QSS = f"""
QMenu {{
    background: {CARD};
    border: 1px solid {BORDER};
    border-radius: 8px;
    padding: 6px;
}}
QMenu::item {{
    background: transparent;
    color: {TEXT};
    padding: 7px 24px 7px 12px;
    border-radius: 6px;
}}
QMenu::item:selected {{
    background: #24406e;
    color: #ffffff;
}}
QMenu::item:disabled {{
    color: #6b7280;
}}
QMenu::separator {{
    height: 1px;
    background: {BORDER};
    margin: 5px 8px;
}}
"""

def apply_theme(app) -> None:
    """Applique le thème à toute l'application (optionnel)."""
    from PySide6.QtGui import QFont

    app.setStyle("Fusion")
    app.setFont(QFont("Segoe UI", 10))
    app.setStyleSheet(APP_STYLESHEET)
