"""Tests Qt de la galerie, du délégué de rejet et de la table (``gui/results_view.py``).

Couvre ``TestRejectDelegate`` (cases de rejet peintes), ``TestGallery``
(vignettes, cache, menus contextuels, sélection) et ``TestTableView``
(menu contextuel et navigation croisée).
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from PySide6.QtCore import (
    QEvent,
    QItemSelectionModel,
    QPoint,
    QPointF,
    QRect,
    Qt,
    QUrl,
)
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPixmap,
)
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractItemView, QMenu, QStyle, QStyleOptionViewItem

import gui.results_view as results_view_mod
from core.models import GpsData, GpsState, PhotoStatus, Severity
from gui.results_view import (
    PhotoFilterProxy,
    PhotoGalleryView,
    PhotoTableModel,
    PhotoTableView,
    RejectColumnDelegate,
    _PhotoCardDelegate,
)
from tests.factories import make_finding, make_photo, make_report
from tests.gui.results_view_helpers import (
    broken,
    column_position,
    photo_a,
    photo_b,
)


def _require_thumbnail(gallery: PhotoGalleryView, path: str) -> QPixmap:
    thumbnail = gallery.thumbnail(path)
    assert thumbnail is not None
    return thumbnail


def _mouse_release_event(pos: QPoint) -> QMouseEvent:
    pt = QPointF(pos)
    try:
        return QMouseEvent(
            QEvent.MouseButtonRelease,
            pt,
            pt,
            pt,
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
    except TypeError:
        return QMouseEvent(
            QEvent.MouseButtonRelease,
            pt,
            pt,
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )


def _key_press_event(key: Qt.Key) -> QKeyEvent:
    return QKeyEvent(QEvent.KeyPress, key, Qt.NoModifier)


def _make_option(
    rect: QRect,
    *,
    selected: bool = False,
    alternate: bool = False,
) -> QStyleOptionViewItem:
    option = QStyleOptionViewItem()
    option.rect = rect
    option.font = QFont("Segoe UI", 10)
    option.fontMetrics = QFontMetrics(option.font)
    option.state = QStyle.State_Enabled
    if selected:
        option.state |= QStyle.State_Selected
    if alternate:
        option.features |= QStyleOptionViewItem.Alternate
    return option


class TestRejectDelegate:
    def test_geometry_helpers(self) -> None:
        delegate = RejectColumnDelegate()
        cell = QRect(0, 0, 80, 40)
        box = delegate.box_rect(cell)
        assert box.width() == delegate.BOX
        assert box.height() == delegate.BOX
        assert box == QRect(29, 9, delegate.BOX, delegate.BOX)
        assert delegate.sizeHint(None, None).width() == 70

    def test_editor_event_mouse_and_keyboard_toggles_and_refuses_locked(
        self, qtbot
    ) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(), broken())))
        delegate = RejectColumnDelegate()
        option = _make_option(QRect(0, 0, 80, 40))
        reject_column = column_position(model, "reject")
        file_column = column_position(model, "file")
        index = model.index(0, reject_column)

        # Clic dans la cellule : bascule.
        assert delegate.editorEvent(_mouse_release_event(QPoint(40, 20)), model, option, index) is True
        assert model.status_code("a.jpg") == PhotoStatus.REJECTED.value

        # Clavier Espace et Entrée : basculent également.
        assert delegate.editorEvent(_key_press_event(Qt.Key_Space), model, option, index) is True
        assert model.status_code("a.jpg") == PhotoStatus.TO_REVIEW.value
        assert delegate.editorEvent(_key_press_event(Qt.Key_Return), model, option, index) is True
        assert model.status_code("a.jpg") == PhotoStatus.REJECTED.value

        # Clic hors de la cellule, autre colonne ou UNUSABLE : refusés.
        assert delegate.editorEvent(_mouse_release_event(QPoint(200, 20)), model, option, index) is False
        assert delegate.editorEvent(
            _mouse_release_event(QPoint(40, 20)),
            model,
            option,
            model.index(0, file_column),
        ) is False
        assert delegate.editorEvent(
            _mouse_release_event(QPoint(40, 20)),
            model,
            option,
            model.index(1, reject_column),
        ) is False

    def test_delegate_follows_permuted_reject_column(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            results_view_mod, "COLUMNS", tuple(reversed(results_view_mod.COLUMNS))
        )
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(), broken())))
        reject_column = column_position(model, "reject")
        file_column = column_position(model, "file")
        assert reject_column != 0
        delegate = RejectColumnDelegate()
        option = _make_option(QRect(0, 0, 80, 40))

        assert delegate.editorEvent(
            _key_press_event(Qt.Key_Space),
            model,
            option,
            model.index(0, reject_column),
        ) is True
        assert model.status_code("a.jpg") == PhotoStatus.REJECTED.value
        assert delegate.editorEvent(
            _key_press_event(Qt.Key_Space),
            model,
            option,
            model.index(0, file_column),
        ) is False

    def test_paint_covers_all_states(self, qtbot) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(), photo_b(), broken())))
        model.set_status_code("a.jpg", PhotoStatus.REJECTED.value)
        delegate = RejectColumnDelegate()
        reject_column = column_position(model, "reject")
        cases = (
            (0, True, False, "#24406e", "#ef4444"),
            (1, False, True, "#1b1f26", "#12141a"),
            (2, False, False, "#171a20", "#1b1e24"),
        )
        for row, selected, alt, background, checkbox_color in cases:
            option = _make_option(QRect(0, 0, 80, 40), selected=selected, alternate=alt)
            pixmap = QPixmap(80, 40)
            pixmap.fill(QColor("#000000"))
            painter = QPainter(pixmap)
            try:
                delegate.paint(painter, option, model.index(row, reject_column))
            finally:
                painter.end()
            image = pixmap.toImage()
            assert image.pixelColor(2, 2).name() == background
            assert image.pixelColor(32, 12).name() == checkbox_color

    def test_paint_locked_view_shows_grey_disabled_checkbox(self, qtbot) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(),)))
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)
        proxy.set_rejections_locked(True)
        delegate = RejectColumnDelegate()
        option = _make_option(QRect(0, 0, 80, 40))
        pixmap = QPixmap(80, 40)
        pixmap.fill(QColor("#000000"))
        painter = QPainter(pixmap)
        try:
            delegate.paint(
                painter, option, proxy.index(0, column_position(model, "reject"))
            )
        finally:
            painter.end()

        # Centre de la case : remplissage gris, pas le cadenas « Non exploitable ».
        assert pixmap.toImage().pixelColor(40, 20).name() == "#2a2d34"


class TestGallery:
    def test_thumbnail_requires_source_path(self, qtbot) -> None:
        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        assert gallery.thumbnail("a.jpg") is None

    def test_is_safe_relative_and_path_overrides_validation(
        self, qtbot, tmp_path: Path
    ) -> None:
        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        assert PhotoGalleryView._is_safe_relative("a.jpg") is True
        assert PhotoGalleryView._is_safe_relative("_Rejected/a.jpg") is True
        for unsafe in ("", "   ", "/abs.jpg", r"\abs.jpg", "C:a.jpg", "../a.jpg", "./a.jpg"):
            assert PhotoGalleryView._is_safe_relative(unsafe) is False
        assert PhotoGalleryView._is_safe_relative(None) is False  # type: ignore[arg-type]

        gallery.set_source_path(tmp_path)
        with pytest.raises(ValueError):
            gallery.set_path_overrides({"old.jpg": "../outside.jpg"})

    def test_thumbnail_reads_image_caches_and_evicts_lru(
        self, qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name, color in (("a.png", "#ff0000"), ("b.png", "#00ff00"), ("c.png", "#0000ff")):
            img = QImage(20, 10, QImage.Format.Format_RGB32)
            img.fill(QColor(color))
            assert img.save(str(tmp_path / name))

        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        gallery.set_source_path(tmp_path)

        first = gallery.thumbnail("a.png")
        second = gallery.thumbnail("a.png")
        assert first is not None and not first.isNull()
        assert first is second
        assert _require_thumbnail(gallery, "absent.png").isNull()
        assert gallery.thumbnail("") is None

        # Éviction LRU quand _CACHE_LIMIT est atteint.
        monkeypatch.setattr(gallery, "_CACHE_LIMIT", 2)
        gallery._thumb_cache.clear()
        assert not _require_thumbnail(gallery, "a.png").isNull()
        assert not _require_thumbnail(gallery, "b.png").isNull()
        # Ré-accès à a.png le replace en fin -> b.png est évincé à l'ajout de c.png.
        assert not _require_thumbnail(gallery, "a.png").isNull()
        assert not _require_thumbnail(gallery, "c.png").isNull()
        assert list(gallery._thumb_cache.keys()) == ["a.png", "c.png"]

    def test_thumbnail_applies_exif_orientation_rotation(
        self, qtbot, dataset_dir: Path, make_jpeg
    ) -> None:
        make_jpeg("rotated.jpg", size=(80, 40), exif_tags={274: 6})
        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        gallery.set_source_path(dataset_dir)

        thumb = gallery.thumbnail("rotated.jpg")
        assert thumb is not None and not thumb.isNull()
        assert thumb.height() > thumb.width()

    def test_unsupported_extension_is_cached_as_null(self, qtbot, tmp_path: Path) -> None:
        (tmp_path / "raw.cr2").write_bytes(b"x")
        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        gallery.set_source_path(tmp_path)
        assert gallery.thumbnail_supported("raw.cr2") is False
        assert gallery.thumbnail_supported("photo.tif") is False
        assert gallery.thumbnail_supported("photo.jpg") is True
        assert gallery.thumbnail_suffix("photo.TIFF") == ".tiff"
        assert gallery.thumbnail_suffix("") == ""
        assert _require_thumbnail(gallery, "raw.cr2").isNull()
        assert "raw.cr2" in gallery._thumb_cache

    def test_thumbnail_io_errors_are_not_cached_and_retry_succeeds(
        self, qtbot, tmp_path: Path
    ) -> None:
        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        gallery.set_source_path(tmp_path)

        # Fichier absent (erreur d'E/S) : pas de mise en cache négative.
        assert _require_thumbnail(gallery, "later.png").isNull()
        assert "later.png" not in gallery._thumb_cache

        image = QImage(20, 10, QImage.Format.Format_RGB32)
        image.fill(QColor("#00ff00"))
        assert image.save(str(tmp_path / "later.png"))
        retried = gallery.thumbnail("later.png")
        assert retried is not None and not retried.isNull()
        assert "later.png" in gallery._thumb_cache

        # Contenu corrompu puis remplacé : l'échec de lecture n'est pas figé non plus.
        (tmp_path / "broken.jpg").write_bytes(b"not an image")
        assert _require_thumbnail(gallery, "broken.jpg").isNull()
        assert "broken.jpg" not in gallery._thumb_cache
        assert image.save(str(tmp_path / "broken.jpg"))
        fixed = gallery.thumbnail("broken.jpg")
        assert fixed is not None and not fixed.isNull()

    def test_card_delegate_distinguishes_unsupported_and_read_error(
        self, qtbot, tmp_path: Path
    ) -> None:
        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        gallery.set_source_path(tmp_path)
        delegate = cast(_PhotoCardDelegate, gallery.itemDelegate())

        assert delegate._thumbnail_placeholder("raw.cr2", "CR2") == (
            "CR2\nFormat non supporté"
        )
        assert delegate._thumbnail_placeholder("photo.tif", "TIFF") == (
            "TIFF\nAperçu TIFF non pris en charge"
        )
        assert delegate._thumbnail_placeholder("PHOTO.TIFF", "TIFF") == (
            "TIFF\nAperçu TIFF non pris en charge"
        )
        assert delegate._thumbnail_placeholder("photo.tif", "") == (
            "Aperçu TIFF non pris en charge"
        )
        assert delegate._thumbnail_placeholder("photo.heic", "HEIC") == (
            "HEIC\nFormat non supporté"
        )
        assert delegate._thumbnail_placeholder("absent.jpg", "JPEG") == (
            "JPEG\nÉchec de lecture"
        )
        assert delegate._thumbnail_placeholder("raw.cr2", "") == "Format non supporté"

        gallery.set_path_overrides({"old.bin": "renamed.tif"})
        assert delegate._thumbnail_placeholder("old.bin", "TIFF") == (
            "TIFF\nAperçu TIFF non pris en charge"
        )

    def test_overrides_follow_preparation(self, qtbot, tmp_path: Path) -> None:
        image = QImage(20, 10, QImage.Format.Format_RGB32)
        image.fill(QColor("#00ff00"))
        assert image.save(str(tmp_path / "renamed.png"))
        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        gallery.set_source_path(tmp_path)
        gallery.set_path_overrides({"old.png": "renamed.png"})
        resolved = gallery.thumbnail("old.png")
        assert resolved is not None and not resolved.isNull()
        assert gallery._path_overrides == {"old.png": "renamed.png"}
        gallery.set_source_path(tmp_path)
        assert gallery._path_overrides == {}
        assert _require_thumbnail(gallery, "old.png").isNull()

    def test_card_delegate_geometry_paint_and_editor_events(
        self, qtbot, dataset_dir: Path, make_jpeg
    ) -> None:
        make_jpeg("a.jpg", size=(80, 60))
        model = PhotoTableModel()
        model.set_report(
            make_report(
                photos=(make_photo("a.jpg"), photo_b(), broken()),
                findings=(make_finding("iso_high", Severity.ATTENTION, ("a.jpg",)),),
            )
        )
        model.set_status_code("b.jpg", PhotoStatus.REJECTED.value)
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)
        reject_column = column_position(model, "reject")

        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        gallery.setModel(proxy)
        gallery.set_source_path(dataset_dir)
        delegate = cast(_PhotoCardDelegate, gallery.itemDelegate())

        # Le délégué tolère ces arguments absents à l'exécution : cas testé volontairement.
        assert delegate.sizeHint(None, None).width() == 200  # type: ignore[arg-type]
        card_rect = QRect(10, 20, 200, 244)
        checkbox = delegate.checkbox_rect(card_rect)
        assert checkbox.topLeft() == QPoint(26, 36)

        cases = (
            (0, True, "#232833", None),
            (1, False, "#1d2027", "#ef4444"),
            (2, False, "#1d2027", "#1b1e24"),
        )
        for row, selected, background, checkbox_color in cases:
            opt = _make_option(card_rect, selected=selected)
            pixmap = QPixmap(220, 280)
            pixmap.fill(QColor("#000000"))
            painter = QPainter(pixmap)
            try:
                delegate.paint(painter, opt, proxy.index(row, reject_column))
            finally:
                painter.end()
            image = pixmap.toImage()
            assert image.pixelColor(card_rect.center().x(), card_rect.top() + 12).name() == background
            if checkbox_color is not None:
                assert image.pixelColor(checkbox.topLeft() + QPoint(3, 3)).name() == checkbox_color

        # Mode rejections_locked : case grisée et clic bloqué.
        opt_base = _make_option(card_rect)
        proxy.set_rejections_locked(True)
        pixmap_locked = QPixmap(220, 280)
        pixmap_locked.fill(QColor("#000000"))
        painter = QPainter(pixmap_locked)
        try:
            delegate.paint(painter, opt_base, proxy.index(1, reject_column))
        finally:
            painter.end()
        assert pixmap_locked.toImage().pixelColor(checkbox.topLeft() + QPoint(3, 3)).name() == "#2a2d34"
        assert (
            delegate.editorEvent(
                _mouse_release_event(checkbox.center()),
                proxy,
                opt_base,
                proxy.index(0, reject_column),
            )
            is False
        )
        proxy.set_rejections_locked(False)

        # Clic hors de la case : ne bascule pas.
        delegate.editorEvent(
            _mouse_release_event(QPoint(120, 150)),
            proxy,
            opt_base,
            proxy.index(0, reject_column),
        )
        assert model.status_code("a.jpg") == PhotoStatus.TO_REVIEW.value

        # Clic dans la case : rejette.
        assert (
            delegate.editorEvent(
                _mouse_release_event(checkbox.center()),
                proxy,
                opt_base,
                proxy.index(0, reject_column),
            )
            is True
        )
        assert model.status_code("a.jpg") == PhotoStatus.REJECTED.value

        # Clavier Espace : restaure.
        assert (
            delegate.editorEvent(
                _key_press_event(Qt.Key_Space),
                proxy,
                opt_base,
                proxy.index(0, reject_column),
            )
            is True
        )
        assert model.status_code("a.jpg") == PhotoStatus.TO_REVIEW.value

        # UNUSABLE verrouillé.
        assert (
            delegate.editorEvent(
                _mouse_release_event(checkbox.center()),
                proxy,
                opt_base,
                proxy.index(2, reject_column),
            )
            is False
        )

    def test_context_menu_actions_and_empty_index(
        self, qtbot, dataset_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (dataset_dir / "a.jpg").write_bytes(b"fake")
        (dataset_dir / "broken.jpg").write_bytes(b"bad")
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(), broken())))
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)

        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        gallery.setModel(proxy)
        gallery.set_source_path(dataset_dir)
        gallery.resize(480, 320)
        gallery.doItemsLayout()

        seen_menus: list[list[tuple[str, bool]]] = []
        trigger_label: list[str | None] = [None]

        # QMenu.exec ouvrirait une boucle modale native hors offscreen : on
        # remplace la classe utilisée par le panneau par une variante non bloquante.
        class FakeMenu(QMenu):
            def exec(self, *_args, **_kwargs):
                seen_menus.append(
                    [
                        (action.text(), action.isEnabled())
                        for action in self.actions()
                        if not action.isSeparator()
                    ]
                )
                label = trigger_label[0]
                if label is not None:
                    for action in self.actions():
                        if action.text() == label:
                            action.trigger()
                            break

        monkeypatch.setattr(results_view_mod, "QMenu", FakeMenu)

        # Clic hors d'une carte : aucun menu ouvert.
        gallery._show_context_menu(QPoint(470, 310))
        assert seen_menus == []

        reject_column = column_position(model, "reject")
        pos_a = gallery.visualRect(proxy.index(0, reject_column)).center()
        pos_broken = gallery.visualRect(proxy.index(1, reject_column)).center()

        trigger_label[0] = "Rejeter la sélection (1)"
        gallery._show_context_menu(pos_a)
        assert model.status_code("a.jpg") == PhotoStatus.REJECTED.value
        assert seen_menus[-1] == [
            ("Rejeter la sélection (1)", True),
            ("Ouvrir la photographie", True),
            ("Ouvrir le dossier de destination", True),
            ("Afficher dans le tableau", True),
            ("Localiser dans la frise temporelle", True),
            ("Localiser dans la carte GPS", True),
        ]

        trigger_label[0] = "Conserver la sélection (1)"
        gallery._show_context_menu(pos_a)
        assert model.status_code("a.jpg") == PhotoStatus.TO_REVIEW.value
        assert seen_menus[-1] == [
            ("Conserver la sélection (1)", True),
            ("Ouvrir la photographie", True),
            ("Ouvrir le dossier de destination", True),
            ("Afficher dans le tableau", True),
            ("Localiser dans la frise temporelle", True),
            ("Localiser dans la carte GPS", True),
        ]

        trigger_label[0] = None
        gallery._show_context_menu(pos_broken)
        assert seen_menus[-1] == [
            ("Non exploitable — état verrouillé", False),
            ("Ouvrir la photographie", True),
            ("Ouvrir le dossier de destination", True),
            ("Afficher dans le tableau", True),
            ("Localiser dans la frise temporelle", False),
            ("Localiser dans la carte GPS", False),
        ]

        proxy.set_rejections_locked(True)
        gallery._show_context_menu(pos_a)
        assert seen_menus[-1] == [
            ("Rejet gelé dans la vue Doublons", False),
            ("Ouvrir la photographie", True),
            ("Ouvrir le dossier de destination", True),
            ("Afficher dans le tableau", True),
            ("Localiser dans la frise temporelle", True),
            ("Localiser dans la carte GPS", True),
        ]

    def test_ctrl_click_multi_selection_and_plain_click_collapses(
        self, qtbot, dataset_dir: Path
    ) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(), photo_b())))
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)

        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        gallery.setModel(proxy)
        gallery.resize(600, 320)
        gallery.show()
        gallery.doItemsLayout()

        events: list[list[str]] = []
        gallery.selectionChanged.connect(events.append)
        viewport = gallery.viewport()
        reject_column = column_position(model, "reject")
        pos_a = gallery.visualRect(proxy.index(0, reject_column)).center()
        pos_b = gallery.visualRect(proxy.index(1, reject_column)).center()

        QTest.mouseClick(viewport, Qt.LeftButton, Qt.NoModifier, pos_a)
        assert gallery.selected_paths() == ["a.jpg"]
        QTest.mouseClick(viewport, Qt.LeftButton, Qt.ControlModifier, pos_b)
        assert gallery.selected_paths() == ["a.jpg", "b.jpg"]
        assert events[-1] == ["a.jpg", "b.jpg"]
        # Clic simple sur une carte d'une sélection multiple : elle devient l'unique sélection.
        QTest.mouseClick(viewport, Qt.LeftButton, Qt.NoModifier, pos_b)
        assert gallery.selected_paths() == ["b.jpg"]
        # Ctrl+clic sur l'unique carte sélectionnée : désélection.
        QTest.mouseClick(viewport, Qt.LeftButton, Qt.ControlModifier, pos_b)
        assert gallery.selected_paths() == []

    def test_context_menu_multi_selection_batch_actions_and_locked(
        self, qtbot, dataset_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in ("a.jpg", "b.jpg", "c.jpg"):
            (dataset_dir / name).write_bytes(b"fake")
        (dataset_dir / "broken.jpg").write_bytes(b"bad")
        model = PhotoTableModel()
        model.set_report(
            make_report(
                photos=(
                    photo_a(),
                    photo_b(),
                    make_photo("c.jpg", datetime_original=datetime(2026, 1, 1, 10, 2, 0)),
                    broken(),
                )
            )
        )
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)

        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        gallery.setModel(proxy)
        gallery.set_source_path(dataset_dir)
        gallery.resize(900, 600)
        gallery.doItemsLayout()

        seen_menus: list[list[tuple[str, bool]]] = []
        trigger_label: list[str | None] = [None]

        class FakeMenu(QMenu):
            def exec(self, *_args, **_kwargs):
                seen_menus.append(
                    [
                        (action.text(), action.isEnabled())
                        for action in self.actions()
                        if not action.isSeparator()
                    ]
                )
                label = trigger_label[0]
                if label is not None:
                    for action in self.actions():
                        if action.text() == label and action.isEnabled():
                            action.trigger()
                            break

        monkeypatch.setattr(results_view_mod, "QMenu", FakeMenu)
        emitted: list[tuple[list[str], bool]] = []
        gallery.rejectionRequested.connect(
            lambda paths, rejected: emitted.append((list(paths), rejected))
        )
        selections: list[list[str]] = []
        gallery.selectionChanged.connect(selections.append)

        reject_column = column_position(model, "reject")
        file_column = column_position(model, "file")
        positions: dict[str, QPoint] = {}
        for row in range(proxy.rowCount()):
            path = proxy.index(row, file_column).data(Qt.DisplayRole)
            positions[path] = gallery.visualRect(
                proxy.index(row, reject_column)
            ).center()
        selection = gallery.selectionModel()

        def select_paths(*paths: str) -> None:
            selection.clearSelection()
            for path in paths:
                row = model.row_of(path)
                assert row is not None
                selection.select(
                    proxy.mapFromSource(model.index(row, reject_column)),
                    QItemSelectionModel.Select,
                )

        # Multi-sélection de deux photos non rejetées : menu de lot, compteur (2).
        select_paths("a.jpg", "b.jpg")
        assert gallery.selected_paths() == ["a.jpg", "b.jpg"]
        assert selections[-1] == ["a.jpg", "b.jpg"]
        gallery._show_context_menu(positions["a.jpg"])
        assert gallery.selected_paths() == ["a.jpg", "b.jpg"]
        assert seen_menus[-1] == [("Rejeter la sélection (2)", True)]

        trigger_label[0] = "Rejeter la sélection (2)"
        gallery._show_context_menu(positions["b.jpg"])
        assert emitted[-1] == (["a.jpg", "b.jpg"], True)
        assert gallery.selected_paths() == ["a.jpg", "b.jpg"]

        # Sélection mixte (une rejetée + une non rejetée) : les deux actions.
        model.set_status_codes(
            {
                "a.jpg": PhotoStatus.REJECTED.value,
                "b.jpg": PhotoStatus.TO_REVIEW.value,
            }
        )
        trigger_label[0] = None
        gallery._show_context_menu(positions["a.jpg"])
        assert seen_menus[-1] == [
            ("Rejeter la sélection (2)", True),
            ("Conserver la sélection (2)", True),
        ]
        trigger_label[0] = "Conserver la sélection (2)"
        gallery._show_context_menu(positions["b.jpg"])
        assert emitted[-1] == (["a.jpg", "b.jpg"], False)

        # Toutes rejetées : seule « Conserver la sélection (2) » est proposée.
        model.set_status_codes({"b.jpg": PhotoStatus.REJECTED.value})
        trigger_label[0] = None
        gallery._show_context_menu(positions["a.jpg"])
        assert seen_menus[-1] == [("Conserver la sélection (2)", True)]

        # Vue Doublons verrouillée : rejet gelé, conservation toujours active.
        model.set_status_codes({"b.jpg": PhotoStatus.TO_REVIEW.value})
        proxy.set_rejections_locked(True)
        gallery._show_context_menu(positions["a.jpg"])
        assert seen_menus[-1] == [
            ("Rejet gelé dans la vue Doublons", False),
            ("Conserver la sélection (2)", True),
        ]
        assert gallery.selected_paths() == ["a.jpg", "b.jpg"]
        proxy.set_rejections_locked(False)
        gallery.doItemsLayout()
        positions = {
            proxy.index(row, file_column).data(Qt.DisplayRole): gallery.visualRect(
                proxy.index(row, reject_column)
            ).center()
            for row in range(proxy.rowCount())
        }

        # Clic droit sur une carte hors sélection : la sélection est remplacée
        # par cette seule carte et le menu carte simple est affiché.
        select_paths("a.jpg", "b.jpg")
        assert gallery.selected_paths() == ["a.jpg", "b.jpg"]
        gallery._show_context_menu(positions["c.jpg"])
        assert gallery.selected_paths() == ["c.jpg"]
        labels = [label for label, _enabled in seen_menus[-1]]
        assert seen_menus[-1][0] == ("Rejeter la sélection (1)", True)
        assert "Ouvrir la photographie" in labels
        assert "Afficher dans le tableau" in labels

    def test_context_menu_open_photo(
        self, qtbot, dataset_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (dataset_dir / "a.jpg").write_bytes(b"fake")
        (dataset_dir / "renamed.jpg").write_bytes(b"fake")
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(),)))
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)

        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        gallery.setModel(proxy)
        gallery.set_source_path(dataset_dir)
        gallery.resize(480, 320)
        gallery.doItemsLayout()

        seen_menus: list[list[tuple[str, bool]]] = []
        trigger_label: list[str | None] = ["Ouvrir la photographie"]

        class FakeMenu(QMenu):
            def exec(self, *_args, **_kwargs):
                seen_menus.append(
                    [
                        (action.text(), action.isEnabled())
                        for action in self.actions()
                        if not action.isSeparator()
                    ]
                )
                label = trigger_label[0]
                if label is not None:
                    for action in self.actions():
                        if action.text() == label:
                            action.trigger()
                            break

        monkeypatch.setattr(results_view_mod, "QMenu", FakeMenu)
        opened: list[QUrl] = []
        open_result = [True]

        def fake_open_url(url: QUrl) -> bool:
            opened.append(url)
            return open_result[0]

        monkeypatch.setattr(QDesktopServices, "openUrl", fake_open_url)

        reject_column = column_position(model, "reject")
        pos_a = gallery.visualRect(proxy.index(0, reject_column)).center()
        gallery._show_context_menu(pos_a)
        assert len(opened) == 1
        assert Path(opened[0].toLocalFile()).resolve() == (dataset_dir / "a.jpg").resolve()

        # Après préparation : le chemin courant (override) est ouvert.
        gallery.set_path_overrides({"a.jpg": "renamed.jpg"})
        gallery._show_context_menu(pos_a)
        assert len(opened) == 2
        assert (
            Path(opened[1].toLocalFile()).resolve()
            == (dataset_dir / "renamed.jpg").resolve()
        )

        # Fichier introuvable : action grisée, aucun appel système.
        gallery.set_path_overrides({"a.jpg": "missing.jpg"})
        gallery._show_context_menu(pos_a)
        assert seen_menus[-1] == [
            ("Rejeter la sélection (1)", True),
            ("Ouvrir la photographie", False),
            ("Ouvrir le dossier de destination", True),
            ("Afficher dans le tableau", True),
            ("Localiser dans la frise temporelle", True),
            ("Localiser dans la carte GPS", True),
        ]
        assert len(opened) == 2

        # Échec d'ouverture : avertissement non bloquant pour les tests.
        warnings: list[tuple] = []
        monkeypatch.setattr(
            results_view_mod,
            "QMessageBox",
            SimpleNamespace(warning=lambda *args: warnings.append(args)),
        )
        gallery.set_path_overrides({})
        open_result[0] = False
        gallery._show_context_menu(pos_a)
        assert len(opened) == 3
        assert len(warnings) == 1
        assert warnings[0][1] == "Ouvrir la photographie"

    def test_context_menu_open_destination_folder(
        self, qtbot, dataset_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (dataset_dir / "a.jpg").write_bytes(b"fake")
        rejected = dataset_dir / "_Rejected"
        rejected.mkdir()
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(),)))
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)

        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        gallery.setModel(proxy)
        gallery.set_source_path(dataset_dir)
        gallery.resize(480, 320)
        gallery.doItemsLayout()

        seen_menus: list[list[tuple[str, bool]]] = []
        trigger_label: list[str | None] = ["Ouvrir le dossier de destination"]

        class FakeMenu(QMenu):
            def exec(self, *_args, **_kwargs):
                seen_menus.append(
                    [
                        (action.text(), action.isEnabled())
                        for action in self.actions()
                        if not action.isSeparator()
                    ]
                )
                label = trigger_label[0]
                if label is not None:
                    for action in self.actions():
                        if action.text() == label:
                            action.trigger()
                            break

        monkeypatch.setattr(results_view_mod, "QMenu", FakeMenu)
        opened: list[QUrl] = []
        open_result = [True]

        def fake_open_url(url: QUrl) -> bool:
            opened.append(url)
            return open_result[0]

        monkeypatch.setattr(QDesktopServices, "openUrl", fake_open_url)

        reject_column = column_position(model, "reject")
        pos_a = gallery.visualRect(proxy.index(0, reject_column)).center()
        gallery._show_context_menu(pos_a)
        assert len(opened) == 1
        assert Path(opened[0].toLocalFile()).resolve() == dataset_dir.resolve()

        # Après préparation : le dossier de destination (override) est ouvert.
        gallery.set_path_overrides({"a.jpg": "_Rejected/a_0001.jpg"})
        gallery._show_context_menu(pos_a)
        assert len(opened) == 2
        assert Path(opened[1].toLocalFile()).resolve() == rejected.resolve()

        # Dossier introuvable : action grisée, aucun appel système.
        gallery.set_path_overrides({"a.jpg": "_Missing/a_0001.jpg"})
        gallery._show_context_menu(pos_a)
        assert seen_menus[-1] == [
            ("Rejeter la sélection (1)", True),
            ("Ouvrir la photographie", False),
            ("Ouvrir le dossier de destination", False),
            ("Afficher dans le tableau", True),
            ("Localiser dans la frise temporelle", True),
            ("Localiser dans la carte GPS", True),
        ]
        assert len(opened) == 2

        warnings: list[tuple] = []
        monkeypatch.setattr(
            results_view_mod,
            "QMessageBox",
            SimpleNamespace(warning=lambda *args: warnings.append(args)),
        )
        gallery.set_path_overrides({})
        open_result[0] = False
        gallery._show_context_menu(pos_a)
        assert len(opened) == 3
        assert len(warnings) == 1
        assert warnings[0][1] == "Ouvrir le dossier de destination"

    def test_context_menu_show_in_table_emits_signal(
        self, qtbot, dataset_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        model = PhotoTableModel()
        model.set_report(make_report(photos=(photo_a(),)))
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)

        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        gallery.setModel(proxy)
        gallery.set_source_path(dataset_dir)
        gallery.resize(480, 320)
        gallery.doItemsLayout()

        class FakeMenu(QMenu):
            def exec(self, *_args, **_kwargs):
                for action in self.actions():
                    if action.text() == "Afficher dans le tableau":
                        action.trigger()
                        break

        monkeypatch.setattr(results_view_mod, "QMenu", FakeMenu)
        emitted: list[str] = []
        gallery.showInTableRequested.connect(emitted.append)

        reject_column = column_position(model, "reject")
        pos_a = gallery.visualRect(proxy.index(0, reject_column)).center()
        gallery._show_context_menu(pos_a)
        assert emitted == ["a.jpg"]

    def test_context_menu_show_in_timeline_emits_signal_and_disables_undated(
        self, qtbot, dataset_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        model = PhotoTableModel()
        model.set_report(
            make_report(
                photos=(
                    photo_a(),
                    make_photo("sans_date.jpg", datetime_original=None),
                )
            )
        )
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)

        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        gallery.setModel(proxy)
        gallery.set_source_path(dataset_dir)
        gallery.resize(480, 320)
        gallery.doItemsLayout()

        seen_menus: list[list[tuple[str, bool]]] = []

        class FakeMenu(QMenu):
            def exec(self, *_args, **_kwargs):
                seen_menus.append(
                    [
                        (action.text(), action.isEnabled())
                        for action in self.actions()
                        if not action.isSeparator()
                    ]
                )
                for action in self.actions():
                    if (
                        action.text() == "Localiser dans la frise temporelle"
                        and action.isEnabled()
                    ):
                        action.trigger()
                        break

        monkeypatch.setattr(results_view_mod, "QMenu", FakeMenu)
        emitted: list[str] = []
        gallery.showInTimelineRequested.connect(emitted.append)

        reject_column = column_position(model, "reject")
        pos_a = gallery.visualRect(proxy.index(0, reject_column)).center()
        pos_undated = gallery.visualRect(proxy.index(1, reject_column)).center()
        gallery._show_context_menu(pos_a)
        assert emitted == ["a.jpg"]
        assert ("Localiser dans la frise temporelle", True) in seen_menus[-1]

        gallery._show_context_menu(pos_undated)
        assert emitted == ["a.jpg"]
        assert ("Localiser dans la frise temporelle", False) in seen_menus[-1]

    def test_context_menu_show_in_gps_map_emits_signal_and_disables_invalid(
        self, qtbot, dataset_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        model = PhotoTableModel()
        model.set_report(
            make_report(
                photos=(
                    photo_a(),
                    make_photo("sans_gps.jpg", gps=None, gps_state=GpsState.ABSENT),
                    make_photo("incomplet.jpg", gps=None, gps_state=GpsState.INCOMPLETE),
                    make_photo(
                        "invalide.jpg",
                        gps=GpsData(latitude=95.0, longitude=2.0),
                        gps_state=GpsState.OK,
                    ),
                    make_photo(
                        "nan_gps.jpg",
                        gps=GpsData(latitude=float("nan"), longitude=2.0),
                        gps_state=GpsState.OK,
                    ),
                )
            )
        )
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)

        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        gallery.setModel(proxy)
        gallery.set_source_path(dataset_dir)
        gallery.resize(900, 600)
        gallery.doItemsLayout()

        seen_menus: list[list[tuple[str, bool]]] = []

        class FakeMenu(QMenu):
            def exec(self, *_args, **_kwargs):
                seen_menus.append(
                    [
                        (action.text(), action.isEnabled())
                        for action in self.actions()
                        if not action.isSeparator()
                    ]
                )
                for action in self.actions():
                    if (
                        action.text() == "Localiser dans la carte GPS"
                        and action.isEnabled()
                    ):
                        action.trigger()
                        break

        monkeypatch.setattr(results_view_mod, "QMenu", FakeMenu)
        emitted: list[str] = []
        gallery.showInGpsMapRequested.connect(emitted.append)

        reject_column = column_position(model, "reject")
        file_column = column_position(model, "file")
        positions = {}
        for row in range(proxy.rowCount()):
            path = proxy.index(row, file_column).data(Qt.DisplayRole)
            positions[path] = gallery.visualRect(
                proxy.index(row, reject_column)
            ).center()

        gallery._show_context_menu(positions["a.jpg"])
        assert emitted == ["a.jpg"]
        labels_a = [label for label, _ in seen_menus[-1]]
        assert (
            labels_a.index("Localiser dans la carte GPS")
            == labels_a.index("Localiser dans la frise temporelle") + 1
        )
        assert ("Localiser dans la carte GPS", True) in seen_menus[-1]

        for bad_path in ("sans_gps.jpg", "incomplet.jpg", "invalide.jpg", "nan_gps.jpg"):
            gallery._show_context_menu(positions[bad_path])
            assert emitted == ["a.jpg"]
            assert ("Localiser dans la carte GPS", False) in seen_menus[-1]


    def test_permuted_columns_gallery_and_card_delegate_follow_identities(
        self, qtbot, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            results_view_mod, "COLUMNS", tuple(reversed(results_view_mod.COLUMNS))
        )
        model = PhotoTableModel()
        model.set_report(
            make_report(
                photos=(photo_a(), photo_b()),
                findings=(make_finding("iso_high", Severity.ATTENTION, ("a.jpg",)),),
            )
        )
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)
        reject_column = column_position(model, "reject")
        file_column = column_position(model, "file")
        assert reject_column != 0
        assert file_column != 1

        gallery = PhotoGalleryView()
        qtbot.addWidget(gallery)
        gallery.setModel(proxy)
        assert gallery.modelColumn() == reject_column
        card = proxy.index(0, reject_column)
        assert PhotoGalleryView._path_of_index(card) == "a.jpg"

        delegate = cast(_PhotoCardDelegate, gallery.itemDelegate())
        card_rect = QRect(10, 20, 200, 244)
        option = _make_option(card_rect)
        checkbox = delegate.checkbox_rect(card_rect)
        pixmap = QPixmap(220, 280)
        pixmap.fill(QColor("#000000"))
        painter = QPainter(pixmap)
        try:
            delegate.paint(painter, option, card)
        finally:
            painter.end()
        image = pixmap.toImage()
        assert image.pixelColor(card_rect.center().x(), card_rect.top() + 12).name() == "#1d2027"
        assert card.flags() & Qt.ItemIsUserCheckable

        # L'état coché provient bien de la colonne « Rejeter » déplacée.
        model.set_status_code("a.jpg", PhotoStatus.REJECTED.value)
        pixmap_checked = QPixmap(220, 280)
        pixmap_checked.fill(QColor("#000000"))
        painter = QPainter(pixmap_checked)
        try:
            delegate.paint(painter, option, card)
        finally:
            painter.end()
        assert pixmap_checked.toImage().pixelColor(
            checkbox.topLeft() + QPoint(3, 3)
        ).name() == "#ef4444"

        gallery.selectionModel().select(card, QItemSelectionModel.ClearAndSelect)
        assert gallery.selected_paths() == ["a.jpg"]


class TestTableView:
    @staticmethod
    def _make_table(qtbot, dataset_dir: Path, photos):
        for photo in photos:
            target = dataset_dir / photo.relative_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"fake")
        model = PhotoTableModel()
        model.set_report(make_report(photos=photos))
        proxy = PhotoFilterProxy()
        proxy.setSourceModel(model)
        table = PhotoTableView()
        qtbot.addWidget(table)
        table.setModel(proxy)
        table.set_source_path(dataset_dir)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setColumnWidth(column_position(model, "reject"), 60)
        table.setColumnWidth(column_position(model, "file"), 190)
        table.resize(900, 400)
        table.show()
        qtbot.waitExposed(table)
        return table, model, proxy

    @staticmethod
    def _positions(table, proxy) -> dict[str, QPoint]:
        file_column = column_position(proxy, "file")
        return {
            proxy.index(row, file_column).data(Qt.DisplayRole): table.visualRect(
                proxy.index(row, file_column)
            ).center()
            for row in range(proxy.rowCount())
        }

    @staticmethod
    def _menu_spy(monkeypatch: pytest.MonkeyPatch):
        seen_menus: list[list[tuple[str, bool]]] = []
        trigger_label: list[str | None] = [None]

        class FakeMenu(QMenu):
            def exec(self, *_args, **_kwargs):
                seen_menus.append(
                    [
                        (action.text(), action.isEnabled())
                        for action in self.actions()
                        if not action.isSeparator()
                    ]
                )
                label = trigger_label[0]
                if label is not None:
                    for action in self.actions():
                        if action.text() == label and action.isEnabled():
                            action.trigger()
                            break

        monkeypatch.setattr(results_view_mod, "QMenu", FakeMenu)
        return seen_menus, trigger_label

    def test_context_menu_single_selection_actions_and_navigation(
        self, qtbot, dataset_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        table, model, proxy = self._make_table(
            qtbot, dataset_dir, (photo_a(), photo_b(), broken())
        )
        positions = self._positions(table, proxy)
        seen_menus, trigger_label = self._menu_spy(monkeypatch)
        emitted: list[tuple[list[str], bool]] = []
        shown_gallery: list[str] = []
        shown_timeline: list[str] = []
        shown_gps: list[str] = []
        table.rejectionRequested.connect(
            lambda paths, rejected: emitted.append((list(paths), rejected))
        )
        table.showInGalleryRequested.connect(shown_gallery.append)
        table.showInTimelineRequested.connect(shown_timeline.append)
        table.showInGpsMapRequested.connect(shown_gps.append)

        # Clic droit sans sélection préalable : sélectionne la ligne et affiche
        # les actions d'état (1) puis la navigation vers les autres vues.
        table._show_context_menu(positions["a.jpg"])
        assert table.selected_paths() == ["a.jpg"]
        assert seen_menus[-1] == [
            ("Rejeter la sélection (1)", True),
            ("Ouvrir la photographie", True),
            ("Ouvrir le dossier de destination", True),
            ("Afficher dans la galerie", True),
            ("Localiser dans la frise temporelle", True),
            ("Localiser dans la carte GPS", True),
        ]

        trigger_label[0] = "Rejeter la sélection (1)"
        table._show_context_menu(positions["a.jpg"])
        assert emitted[-1] == (["a.jpg"], True)
        assert table.selected_paths() == ["a.jpg"]

        # Photo rejetée : seule « Conserver la sélection (1) » est proposée.
        model.set_status_codes({"a.jpg": PhotoStatus.REJECTED.value})
        trigger_label[0] = "Conserver la sélection (1)"
        table._show_context_menu(positions["a.jpg"])
        assert seen_menus[-1] == [
            ("Conserver la sélection (1)", True),
            ("Ouvrir la photographie", True),
            ("Ouvrir le dossier de destination", True),
            ("Afficher dans la galerie", True),
            ("Localiser dans la frise temporelle", True),
            ("Localiser dans la carte GPS", True),
        ]
        assert emitted[-1] == (["a.jpg"], False)

        # Clic droit sur une autre ligne : remplace la sélection ; photo datée
        # sans GPS -> localisation GPS désactivée, galerie et frise actives.
        trigger_label[0] = None
        table._show_context_menu(positions["b.jpg"])
        assert table.selected_paths() == ["b.jpg"]
        assert seen_menus[-1] == [
            ("Rejeter la sélection (1)", True),
            ("Ouvrir la photographie", True),
            ("Ouvrir le dossier de destination", True),
            ("Afficher dans la galerie", True),
            ("Localiser dans la frise temporelle", True),
            ("Localiser dans la carte GPS", False),
        ]
        trigger_label[0] = "Afficher dans la galerie"
        table._show_context_menu(positions["b.jpg"])
        trigger_label[0] = "Localiser dans la frise temporelle"
        table._show_context_menu(positions["b.jpg"])
        trigger_label[0] = "Localiser dans la carte GPS"
        table._show_context_menu(positions["b.jpg"])
        assert shown_gallery == ["b.jpg"]
        assert shown_timeline == ["b.jpg"]
        assert shown_gps == []

        # Localisation GPS active sur la photo géolocalisée.
        trigger_label[0] = "Localiser dans la carte GPS"
        table._show_context_menu(positions["a.jpg"])
        assert shown_gps == ["a.jpg"]

        # Photo non exploitable : action verrouillée + navigation, même depuis
        # la colonne « Rejeter » (case à cocher) du tableau.
        trigger_label[0] = None
        table._show_context_menu(positions["broken.jpg"])
        assert table.selected_paths() == ["broken.jpg"]
        assert seen_menus[-1] == [
            ("Non exploitable — état verrouillé", False),
            ("Ouvrir la photographie", True),
            ("Ouvrir le dossier de destination", True),
            ("Afficher dans la galerie", True),
            ("Localiser dans la frise temporelle", False),
            ("Localiser dans la carte GPS", False),
        ]

        # Clic hors des lignes : aucun menu.
        before_count = len(seen_menus)
        outside = table.viewport().rect().bottomRight() - QPoint(2, 2)
        table._show_context_menu(outside)
        assert len(seen_menus) == before_count

    def test_context_menu_multi_selection_batch_actions_and_locked(
        self, qtbot, dataset_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        table, model, proxy = self._make_table(
            qtbot, dataset_dir, (photo_a(), photo_b(), broken())
        )
        positions = self._positions(table, proxy)
        seen_menus, trigger_label = self._menu_spy(monkeypatch)
        emitted: list[tuple[list[str], bool]] = []
        table.rejectionRequested.connect(
            lambda paths, rejected: emitted.append((list(paths), rejected))
        )
        selections: list[list[str]] = []
        table.selectionChanged.connect(selections.append)
        selection = table.selectionModel()

        file_column = column_position(model, "file")

        def select_paths(*paths: str) -> None:
            selection.clearSelection()
            for path in paths:
                row = model.row_of(path)
                assert row is not None
                proxy_index = proxy.mapFromSource(model.index(row, file_column))
                selection.select(
                    proxy_index,
                    QItemSelectionModel.Select | QItemSelectionModel.Rows,
                )

        # Deux photos non rejetées : action de lot seule, sans navigation.
        select_paths("a.jpg", "b.jpg")
        assert table.selected_paths() == ["a.jpg", "b.jpg"]
        assert selections[-1] == ["a.jpg", "b.jpg"]
        table._show_context_menu(positions["a.jpg"])
        assert table.selected_paths() == ["a.jpg", "b.jpg"]
        assert seen_menus[-1] == [("Rejeter la sélection (2)", True)]
        trigger_label[0] = "Rejeter la sélection (2)"
        table._show_context_menu(positions["b.jpg"])
        assert emitted[-1] == (["a.jpg", "b.jpg"], True)
        assert table.selected_paths() == ["a.jpg", "b.jpg"]

        # Sélection mixte : les deux actions d'état, compteur (2).
        model.set_status_codes(
            {
                "a.jpg": PhotoStatus.REJECTED.value,
                "b.jpg": PhotoStatus.TO_REVIEW.value,
            }
        )
        trigger_label[0] = None
        table._show_context_menu(positions["a.jpg"])
        assert seen_menus[-1] == [
            ("Rejeter la sélection (2)", True),
            ("Conserver la sélection (2)", True),
        ]
        trigger_label[0] = "Conserver la sélection (2)"
        table._show_context_menu(positions["b.jpg"])
        assert emitted[-1] == (["a.jpg", "b.jpg"], False)
        assert table.selected_paths() == ["a.jpg", "b.jpg"]

        # Toutes rejetées : seule « Conserver la sélection (2) ».
        model.set_status_codes({"b.jpg": PhotoStatus.REJECTED.value})
        trigger_label[0] = None
        table._show_context_menu(positions["a.jpg"])
        assert seen_menus[-1] == [("Conserver la sélection (2)", True)]

        # Vue Doublons verrouillée : rejet gelé désactivé, conservation active.
        model.set_status_codes({"b.jpg": PhotoStatus.TO_REVIEW.value})
        proxy.set_rejections_locked(True)
        table._show_context_menu(positions["a.jpg"])
        assert seen_menus[-1] == [
            ("Rejet gelé dans la vue Doublons", False),
            ("Conserver la sélection (2)", True),
        ]
        assert table.selected_paths() == ["a.jpg", "b.jpg"]
        proxy.set_rejections_locked(False)

        # Photo non exploitable dans la sélection : exclue du compteur et des actions.
        model.set_status_codes(
            {
                "a.jpg": PhotoStatus.TO_REVIEW.value,
                "b.jpg": PhotoStatus.REJECTED.value,
            }
        )
        select_paths("a.jpg", "broken.jpg")
        table._show_context_menu(positions["a.jpg"])
        assert table.selected_paths() == ["a.jpg", "broken.jpg"]
        assert seen_menus[-1] == [("Rejeter la sélection (1)", True)]
        trigger_label[0] = "Rejeter la sélection (1)"
        table._show_context_menu(positions["a.jpg"])
        assert emitted[-1] == (["a.jpg"], True)

        # Clic droit sur une ligne hors sélection : elle devient l'unique sélection.
        trigger_label[0] = None
        table._show_context_menu(positions["b.jpg"])
        assert table.selected_paths() == ["b.jpg"]
        assert seen_menus[-1] == [
            ("Conserver la sélection (1)", True),
            ("Ouvrir la photographie", True),
            ("Ouvrir le dossier de destination", True),
            ("Afficher dans la galerie", True),
            ("Localiser dans la frise temporelle", True),
            ("Localiser dans la carte GPS", False),
        ]

    def test_context_menu_open_photo_and_destination_folder(
        self, qtbot, dataset_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        table, _model, proxy = self._make_table(qtbot, dataset_dir, (photo_a(),))
        positions = self._positions(table, proxy)
        seen_menus, trigger_label = self._menu_spy(monkeypatch)
        opened: list[QUrl] = []
        open_result = [True]

        def fake_open_url(url: QUrl) -> bool:
            opened.append(url)
            return open_result[0]

        monkeypatch.setattr(QDesktopServices, "openUrl", fake_open_url)

        trigger_label[0] = "Ouvrir la photographie"
        table._show_context_menu(positions["a.jpg"])
        assert len(opened) == 1
        assert Path(opened[0].toLocalFile()).resolve() == (dataset_dir / "a.jpg").resolve()

        # Après préparation : le chemin courant (override) est ouvert.
        (dataset_dir / "renamed.jpg").write_bytes(b"fake")
        table.set_path_overrides({"a.jpg": "renamed.jpg"})
        table._show_context_menu(positions["a.jpg"])
        assert len(opened) == 2
        assert (
            Path(opened[1].toLocalFile()).resolve()
            == (dataset_dir / "renamed.jpg").resolve()
        )

        # Fichier introuvable : action grisée, aucun appel système.
        table.set_path_overrides({"a.jpg": "missing.jpg"})
        table._show_context_menu(positions["a.jpg"])
        assert ("Ouvrir la photographie", False) in seen_menus[-1]
        assert len(opened) == 2

        # Échec d'ouverture : avertissement non bloquant pour les tests.
        warnings: list[tuple] = []
        monkeypatch.setattr(
            results_view_mod,
            "QMessageBox",
            SimpleNamespace(warning=lambda *args: warnings.append(args)),
        )
        table.set_path_overrides({})
        open_result[0] = False
        table._show_context_menu(positions["a.jpg"])
        assert len(opened) == 3
        assert len(warnings) == 1
        assert warnings[0][1] == "Ouvrir la photographie"

        # Ouverture du dossier de destination, avec override après préparation.
        opened.clear()
        warnings.clear()
        open_result[0] = True
        trigger_label[0] = "Ouvrir le dossier de destination"
        table._show_context_menu(positions["a.jpg"])
        assert len(opened) == 1
        assert Path(opened[0].toLocalFile()).resolve() == dataset_dir.resolve()

        rejected = dataset_dir / "_Rejected"
        rejected.mkdir()
        table.set_path_overrides({"a.jpg": "_Rejected/a_0001.jpg"})
        table._show_context_menu(positions["a.jpg"])
        assert len(opened) == 2
        assert Path(opened[1].toLocalFile()).resolve() == rejected.resolve()

        # Dossier introuvable : action grisée, aucun appel système.
        table.set_path_overrides({"a.jpg": "_Missing/a_0001.jpg"})
        table._show_context_menu(positions["a.jpg"])
        assert ("Ouvrir le dossier de destination", False) in seen_menus[-1]
        assert len(opened) == 2

        table.set_path_overrides({})
        open_result[0] = False
        table._show_context_menu(positions["a.jpg"])
        assert len(opened) == 3
        assert len(warnings) == 1
        assert warnings[0][1] == "Ouvrir le dossier de destination"
