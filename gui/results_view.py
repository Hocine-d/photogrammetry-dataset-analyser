"""Vue des résultats : modèle, filtres, tableau de bord et galerie.

Couche présentation : le domaine conserve ``kept`` et ``to_review`` distincts
(audit, préparation, rapports) ; l'interface les affiche comme une seule
« Conservée ». Le mapping ``STATUS_GROUP_OF_CODE`` / ``STATUS_GROUP_LABELS``
est la seule source de vérité du wording affiché (tableau, galerie, frise,
filtre). La frise temporelle est définie dans ``gui/timeline_view.py``.

L'ordre, les libellés, les largeurs, le rendu et le tri des colonnes du
tableau sont déclarés par ``COLUMNS`` (``TableColumn``) ; tous les accès et
réglages du tableau référencent une colonne par sa clé sémantique, jamais par
sa position. La colonne « Rejeter » du tableau utilise un délégué dédié
(``RejectColumnDelegate``). La galerie propose un menu contextuel (clic droit) ;
après une préparation, elle résout les vignettes via une table de
correspondance « clé d'analyse → emplacement courant » sans jamais muter le
rapport (``relative_path`` reste la clé unique).

Performance : index chemin → ligne en O(1), mises à jour groupées des statuts
en un seul ``dataChanged``, tri numérique stable sur les colonnes numériques,
cache LRU des vignettes dans la galerie.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from html import escape as html_escape
from pathlib import Path, PureWindowsPath
from urllib.parse import quote, unquote

from PySide6.QtCore import (
    QAbstractTableModel,
    QEvent,
    QItemSelectionModel,
    QModelIndex,
    QPersistentModelIndex,
    QPoint,
    QRect,
    QRectF,
    QSize,
    QSortFilterProxyModel,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QImageIOHandler,
    QImageReader,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from core.models import (
    ORIENTATION_LABELS,
    SEVERITY_LABELS,
    SEVERITY_ORDER,
    STATUS_GROUP_LABELS,
    STATUS_GROUP_OF_CODE,
    DatasetReport,
    PhotoRecord,
    PhotoStatus,
    ReadResult,
    Severity,
)
from core.time_range import format_time_range
from gui import CONTEXT_MENU_QSS
from gui.gps_projection import is_valid_lat_lon
from gui.photo_detail import SEVERITY_COLORS
from gui.report_precompute import get_precompute
from gui.ui_helpers import IdleTextComboBox
from gui.workflow_state import (
    LOCK_REASON_DUPLICATES,
    lock_reason_menu_label,
    lock_reason_tooltip,
    model_lock_reason,
)
from rules.base_rule import normalize_text_key
from rules.catalog import (
    RuleCategory,
    ordered_rule_ids,
    photo_findings_index,
    rule_category,
    rule_label,
)
from rules.messages import fr_number, fr_shutter, fr_volume
from rules.profile import (
    DEFAULT_FOCAL_ROUNDING_MM,
    build_groups,
    group_key,
    has_summary_metadata,
)


@dataclass(frozen=True, slots=True)
class TableColumn:
    """Déclaration d'une colonne du tableau des résultats de l'étape 2.

    ``key`` est l'identité sémantique de la colonne (jamais sa position) ;
    ``label`` est son en-tête affiché. ``display`` produit le texte d'une
    cellule à partir du modèle, de l'enregistrement et du code de statut.
    ``sort_key`` fournit la clé de tri de la colonne ; sans elle, le tri est
    un tri texte insensible à la casse sur le texte affiché. ``width`` est la
    largeur initiale en pixels (``None`` = largeur Qt par défaut) et
    ``initial_sort`` marque la colonne du tri initial croissant.
    """

    key: str
    label: str
    width: int | None = None
    initial_sort: bool = False
    display: Callable[[PhotoTableModel, PhotoRecord, str], str] | None = None
    sort_key: Callable[[PhotoTableModel, PhotoRecord, int], object] | None = None


def _display_reject(_model: PhotoTableModel, _record: PhotoRecord, _status: str) -> str:
    return ""


def _display_file(_model: PhotoTableModel, record: PhotoRecord, _status: str) -> str:
    return record.relative_path


def _display_datetime(_model: PhotoTableModel, record: PhotoRecord, _status: str) -> str:
    # Date de prise de vue telle qu'enregistrée (heure murale, décalage non
    # appliqué) : AAAA-MM-JJ HH:MM:SS permet le tri texte.
    return (
        record.datetime_original.strftime("%Y-%m-%d %H:%M:%S")
        if record.datetime_original else "\u2014"
    )


def _display_dimensions(_model: PhotoTableModel, record: PhotoRecord, _status: str) -> str:
    if record.width_effective is not None and record.height_effective is not None:
        return f"{record.width_effective}×{record.height_effective}"
    return "—"


def _display_orientation(_model: PhotoTableModel, record: PhotoRecord, _status: str) -> str:
    return ORIENTATION_LABELS.get(record.orientation.value if record.orientation else "", "—")


def _display_camera(_model: PhotoTableModel, record: PhotoRecord, _status: str) -> str:
    return record.camera_label or "—"


def _display_focal(_model: PhotoTableModel, record: PhotoRecord, _status: str) -> str:
    return f"{fr_number(record.focal_length_mm, 1)} mm" if record.focal_length_mm else "—"


def _display_aperture(_model: PhotoTableModel, record: PhotoRecord, _status: str) -> str:
    return f"f/{fr_number(record.aperture_f, 1)}" if record.aperture_f else "—"


def _display_iso(_model: PhotoTableModel, record: PhotoRecord, _status: str) -> str:
    return str(record.iso) if record.iso is not None else "—"


def _display_shutter(_model: PhotoTableModel, record: PhotoRecord, _status: str) -> str:
    return fr_shutter(record.exposure_time_s) if record.exposure_time_s else "—"


def _display_gps(_model: PhotoTableModel, record: PhotoRecord, _status: str) -> str:
    return "Oui" if record.has_gps else "Non"


def _display_format(_model: PhotoTableModel, record: PhotoRecord, _status: str) -> str:
    return record.format or "—"


def _display_status(_model: PhotoTableModel, _record: PhotoRecord, status: str) -> str:
    return display_status_label(status)


def _display_severity(model: PhotoTableModel, record: PhotoRecord, _status: str) -> str:
    if not model.findings_for_path(record.relative_path):
        return "\u2014"
    severity = model.severity_for_path(record.relative_path)
    return SEVERITY_LABELS.get(severity, severity)


def _numeric_sort_value(value) -> float:
    return float(value) if value is not None else float("-inf")


def _sort_reject(model: PhotoTableModel, record: PhotoRecord, row: int) -> object:
    status_code = getattr(model, "status_code", None)
    if callable(status_code):
        return status_code(record.relative_path) == PhotoStatus.REJECTED.value
    column = _model_column_index(model, "reject")
    if column is None:
        return False
    return _is_checked(model.data(model.index(row, column), Qt.CheckStateRole))


def _sort_file(_model: PhotoTableModel, record: PhotoRecord, _row: int) -> object:
    return record.relative_path.casefold()


def _sort_datetime(_model: PhotoTableModel, record: PhotoRecord, _row: int) -> object:
    return (
        record.datetime_original.strftime("%Y-%m-%d %H:%M:%S")
        if record.datetime_original else "\u2014"
    )


def _sort_dimensions(_model: PhotoTableModel, record: PhotoRecord, _row: int) -> object:
    return _numeric_sort_value(
        (record.width_effective or 0) * (record.height_effective or 0)
    )


def _sort_focal(_model: PhotoTableModel, record: PhotoRecord, _row: int) -> object:
    return _numeric_sort_value(record.focal_length_mm)


def _sort_aperture(_model: PhotoTableModel, record: PhotoRecord, _row: int) -> object:
    return _numeric_sort_value(record.aperture_f)


def _sort_iso(_model: PhotoTableModel, record: PhotoRecord, _row: int) -> object:
    return _numeric_sort_value(record.iso)


def _sort_shutter(_model: PhotoTableModel, record: PhotoRecord, _row: int) -> object:
    return _numeric_sort_value(record.exposure_time_s)


def _sort_camera(_model: PhotoTableModel, record: PhotoRecord, _row: int) -> object:
    return (record.camera_label or "—").casefold()


def _sort_gps(_model: PhotoTableModel, record: PhotoRecord, _row: int) -> object:
    return "oui" if record.has_gps else "non"


def _sort_format(_model: PhotoTableModel, record: PhotoRecord, _row: int) -> object:
    return (record.format or "—").casefold()


def _sort_severity(model: PhotoTableModel, record: PhotoRecord, _row: int) -> object:
    rules = (
        model.findings_for_path(record.relative_path)
        if hasattr(model, "findings_for_path")
        else model._findings_by_photo.get(record.relative_path, ())
    )
    if not rules:
        return len(SEVERITY_ORDER)
    severity = (
        model.severity_for_path(record.relative_path)
        if hasattr(model, "severity_for_path")
        else model._severity_by_photo.get(record.relative_path)
    )
    return _SEVERITY_RANK.get(severity, len(SEVERITY_ORDER))


#: Déclaration centrale du tableau de l'étape 2 : ordre visible, libellés,
#: largeurs initiales, rendu des cellules, tri et colonne du tri initial.
#: Tous les accès et réglages du tableau se rattachent à ``key``, jamais à
#: une position numérique.
COLUMNS: tuple[TableColumn, ...] = (
    TableColumn(
        "reject", "Rejeter", width=60,
        display=_display_reject, sort_key=_sort_reject,
    ),
    TableColumn(
        "file", "Fichier", width=190, initial_sort=True,
        display=_display_file, sort_key=_sort_file,
    ),
    TableColumn(
        "datetime", "Date et heure", width=150,
        display=_display_datetime, sort_key=_sort_datetime,
    ),
    TableColumn(
        "dimensions", "Dimensions",
        display=_display_dimensions, sort_key=_sort_dimensions,
    ),
    TableColumn("orientation", "Orientation", display=_display_orientation),
    TableColumn("camera", "Appareil", display=_display_camera, sort_key=_sort_camera),
    TableColumn("focal", "Focale", display=_display_focal, sort_key=_sort_focal),
    TableColumn("aperture", "Ouverture", display=_display_aperture, sort_key=_sort_aperture),
    TableColumn("iso", "ISO", display=_display_iso, sort_key=_sort_iso),
    TableColumn("shutter", "Vitesse", display=_display_shutter, sort_key=_sort_shutter),
    TableColumn("gps", "GPS", display=_display_gps, sort_key=_sort_gps),
    TableColumn("format", "Format", display=_display_format, sort_key=_sort_format),
    TableColumn("status", "Statut", display=_display_status),
    TableColumn(
        "severity", "Niveau",
        display=_display_severity, sort_key=_sort_severity,
    ),
)


def _declared_column_index(
    key: str, columns: tuple[TableColumn, ...] | None = None
) -> int | None:
    for index, column in enumerate(COLUMNS if columns is None else columns):
        if column.key == key:
            return index
    return None


def _declared_column_spec(
    column: int, columns: tuple[TableColumn, ...] | None = None
) -> TableColumn | None:
    declared = COLUMNS if columns is None else columns
    if 0 <= column < len(declared):
        return declared[column]
    return None


def _source_model(model):
    """Modèle source derrière un proxy Qt, ou ``model`` lui-même."""
    source_model_fn = getattr(model, "sourceModel", None)
    if callable(source_model_fn):
        source = source_model_fn()
        if source is not None:
            return source
    return model


def _model_column_index(model, key: str) -> int | None:
    """Position courante de la colonne sémantique ``key`` dans ``model``."""
    source = _source_model(model)
    lookup = getattr(source, "column_index", None)
    if callable(lookup):
        return lookup(key)
    return _declared_column_index(key)


def _model_column_spec(model, column: int) -> TableColumn | None:
    source = _source_model(model)
    lookup = getattr(source, "column_spec", None)
    if callable(lookup):
        return lookup(column)
    return _declared_column_spec(column)


def _model_column_key(model, column: int) -> str | None:
    source = _source_model(model)
    lookup = getattr(source, "column_key", None)
    if callable(lookup):
        return lookup(column)
    spec = _declared_column_spec(column)
    return spec.key if spec is not None else None


def _index_column_key(index: QModelIndex) -> str | None:
    """Clé sémantique de la colonne d'un index de modèle ou de proxy."""
    if not index.isValid():
        return None
    model = index.model()
    if model is None:
        return None
    map_to_source = getattr(model, "mapToSource", None)
    source_model_fn = getattr(model, "sourceModel", None)
    if callable(map_to_source) and callable(source_model_fn):
        source_model = source_model_fn()
        if source_model is not None:
            source_index = map_to_source(index)
            if source_index.isValid():
                return _model_column_key(source_model, source_index.column())
    return _model_column_key(model, index.column())


def _sibling_display_text(index: QModelIndex, key: str) -> str:
    """Texte affiché de la colonne sémantique ``key`` sur la ligne de ``index``."""
    column = _model_column_index(index.model(), key)
    if column is None:
        return ""
    return index.sibling(index.row(), column).data(Qt.DisplayRole) or ""


def _is_checked(value) -> bool:
    """Vrai pour ``True`` ou l'état « coché » (2), quelle que soit la
    représentation PySide6 : int, enum Qt.CheckState, bool ou None.

    On lit .value sans jamais faire int(enum) ni bool(enum) : ces conversions
    peuvent lever TypeError ou renvoyer True même pour Qt.Unchecked.
    """
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value == 2
    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, int):
        return enum_value == 2
    return False


def _role_value(role) -> int:
    """Valeur numérique d'un rôle Qt, ou -1 si elle est introuvable."""
    if isinstance(role, int):
        return role
    return getattr(role, "value", -1)


# --------------------------------------------------------------------------
# Couche présentation : kept + to_review = « Conservée » à l'écran uniquement.
# STATUS_GROUP_OF_CODE / STATUS_GROUP_LABELS sont définis dans core.models
# (source canonique partagée avec le rapport HTML).
# --------------------------------------------------------------------------
_SEVERITY_BY_LABEL: dict[str, str] = {
    text: code for code, text in SEVERITY_LABELS.items()
}
_SEVERITY_RANK: dict[str, int] = {
    level: idx for idx, level in enumerate(SEVERITY_ORDER)
}


def display_status_label(code: str) -> str:
    """Libellé affiché dans l'interface pour un code de statut domaine."""
    return STATUS_GROUP_LABELS.get(STATUS_GROUP_OF_CODE.get(code, ""), code)


def SEVERITY_LABELS_inverse(label: str) -> str:  # noqa: N802 (API conservée)
    """Retourne le code de sévérité associé à un libellé français (O(1))."""
    return _SEVERITY_BY_LABEL.get(label, label)


class PhotoTableModel(QAbstractTableModel):
    """Modèle dont les PhotoRecord en entrée restent immuables.

    Ajouts (append_records), signalements et statuts sont mis à jour.
    """

    #: Émis après bascule via setData : (chemin relatif, rejeté ?).
    rejectionToggled = Signal(str, bool)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._columns = tuple(COLUMNS)
        self._column_index_by_key = {
            column.key: index for index, column in enumerate(self._columns)
        }
        if len(self._column_index_by_key) != len(self._columns):
            raise ValueError("Clés de colonnes dupliquées dans la déclaration COLUMNS")
        self._records: list[PhotoRecord] = []
        self._status_codes: dict[str, str] = {}
        self._findings_by_photo: dict[str, list[str]] = {}
        self._severity_by_photo: dict[str, str] = {}
        self._row_by_path: dict[str, int] = {}

    # -- alimentation ------------------------------------------------------
    def clear(self) -> None:
        self.beginResetModel()
        self._records = []
        self._status_codes = {}
        self._findings_by_photo = {}
        self._severity_by_photo = {}
        self._row_by_path = {}
        self.endResetModel()

    def set_report(self, report: DatasetReport) -> None:
        self.beginResetModel()
        self._records = list(report.photos)
        self._row_by_path = {r.relative_path: i for i, r in enumerate(self._records)}
        self._status_codes = {
            photo.relative_path: (
                PhotoStatus.UNUSABLE.value
                if photo.read_result == ReadResult.UNREADABLE
                else PhotoStatus.TO_REVIEW.value
            )
            for photo in report.photos
        }
        # Constats de profil exclus : voir rules.catalog.photo_findings_index.
        self._findings_by_photo, rule_levels = photo_findings_index(report.findings)
        self._recompute_severities(rule_levels)
        self.endResetModel()

    def _recompute_severities(self, rule_levels: Mapping[str, str]) -> None:
        self._severity_by_photo = {}
        for path, rules in self._findings_by_photo.items():
            best_rank = None
            best_level = "information"
            for rule in rules:
                level = rule_levels.get(rule)
                if level is None:
                    continue
                rank = _SEVERITY_RANK.get(level)
                if rank is not None and (best_rank is None or rank < best_rank):
                    best_rank = rank
                    best_level = level
            self._severity_by_photo[path] = best_level

    def append_records(self, records: Sequence[PhotoRecord]) -> None:
        """Ajout groupé de photographies sans doublon (dans le modèle ni dans ``records``)."""
        seen = set(self._row_by_path)
        fresh: list[PhotoRecord] = []
        for record in records:
            if record.relative_path in seen:
                continue
            seen.add(record.relative_path)
            fresh.append(record)
        if not fresh:
            return
        first = len(self._records)
        self.beginInsertRows(QModelIndex(), first, first + len(fresh) - 1)
        for offset, record in enumerate(fresh):
            self._records.append(record)
            self._row_by_path[record.relative_path] = first + offset
            self._status_codes[record.relative_path] = (
                PhotoStatus.UNUSABLE.value
                if record.read_result == ReadResult.UNREADABLE
                else PhotoStatus.TO_REVIEW.value
            )
        self.endInsertRows()

    def set_findings(
        self, findings_by_photo: Mapping[str, list[str]], rule_levels: Mapping[str, str]
    ) -> None:
        """Mise à jour groupée des signalements (fin d'analyse)."""
        self.beginResetModel()
        self._findings_by_photo = {k: list(v) for k, v in findings_by_photo.items()}
        self._recompute_severities(rule_levels)
        self.endResetModel()

    # -- accès -------------------------------------------------------------
    def record(self, row: int) -> PhotoRecord | None:
        if 0 <= row < len(self._records):
            return self._records[row]
        return None

    def relative_path(self, row: int) -> str | None:
        record = self.record(row)
        return record.relative_path if record else None

    def row_of(self, relative_path: str) -> int | None:
        """Ligne d'un chemin en O(1)."""
        return self._row_by_path.get(relative_path)

    def findings_for_path(self, relative_path: str) -> tuple[str, ...]:
        """Identifiants des signalements associés à ``relative_path``."""
        return tuple(self._findings_by_photo.get(relative_path, ()))

    def severity_for_path(self, relative_path: str) -> str:
        """Code de sévérité le plus grave de ``relative_path``."""
        return self._severity_by_photo.get(relative_path, "information")

    @property
    def columns(self) -> tuple[TableColumn, ...]:
        return self._columns

    def column_index(self, key: str) -> int | None:
        """Position courante de la colonne sémantique ``key`` (``None`` si absente)."""
        return self._column_index_by_key.get(key)

    def column_spec(self, column: int) -> TableColumn | None:
        if 0 <= column < len(self._columns):
            return self._columns[column]
        return None

    def column_key(self, column: int) -> str | None:
        spec = self.column_spec(column)
        return spec.key if spec is not None else None

    def initial_sort_column(self) -> int | None:
        """Position de la colonne marquée pour le tri initial, si elle existe."""
        for index, column in enumerate(self._columns):
            if column.initial_sort:
                return index
        return None

    def row_index(self, row: int) -> QModelIndex:
        """Index de ligne sur une colonne d'ancrage (indépendante du sens des colonnes)."""
        return self.index(row, 0)

    def _row_span(self, row: int) -> tuple[QModelIndex, QModelIndex]:
        """Bornes d'une ligne complète pour ``dataChanged``."""
        return self.row_index(row), self.index(row, max(0, len(self._columns) - 1))

    def status_code(self, relative_path: str) -> str:
        return self._status_codes.get(relative_path, PhotoStatus.TO_REVIEW.value)

    def _assignable_status(self, code: str) -> bool:
        """Un statut assignable depuis l'interface : codes du domaine, hors
        UNUSABLE (réservé au rapport, verrouillé à l'écran)."""
        return code in (
            PhotoStatus.TO_REVIEW.value,
            PhotoStatus.KEPT.value,
            PhotoStatus.REJECTED.value,
        )

    def set_status_code(self, relative_path: str, code: str) -> None:
        row = self._row_by_path.get(relative_path)
        current = self._status_codes.get(relative_path)
        if row is None or current is None or current == PhotoStatus.UNUSABLE.value:
            return
        if not self._assignable_status(code):
            return
        self._status_codes[relative_path] = code
        first, last = self._row_span(row)
        self.dataChanged.emit(first, last)

    def set_status_codes(self, codes: Mapping[str, str]) -> None:
        """Mise à jour groupée : un seul dataChanged pour tout le lot.

        Comme set_status_code : refuse UNUSABLE (verrouillé) et tout code hors
        du domaine — la vue affiche des décisions, elle n'en invente pas.
        """
        rows = []
        for path, code in codes.items():
            row = self._row_by_path.get(path)
            current = self._status_codes.get(path)
            if row is None or current is None or current == PhotoStatus.UNUSABLE.value:
                continue
            if not self._assignable_status(code):
                continue
            self._status_codes[path] = code
            rows.append(row)
        if rows:
            first, _ = self._row_span(min(rows))
            _, last = self._row_span(max(rows))
            self.dataChanged.emit(first, last)

    def paths(self) -> list[str]:
        return [record.relative_path for record in self._records]

    @property
    def records(self) -> tuple[PhotoRecord, ...]:
        return tuple(self._records)

    # -- Qt ----------------------------------------------------------------
    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: B008 - API Qt
        return 0 if parent.isValid() else len(self._records)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: B008 - API Qt
        return len(self._columns)

    def headerData(self, section: int, orientation, role: int = Qt.DisplayRole):
        if orientation == Qt.Horizontal:
            spec = self.column_spec(section)
            if spec is not None:
                if _role_value(role) == _role_value(Qt.TextAlignmentRole):
                    return Qt.AlignCenter
                if _role_value(role) == _role_value(Qt.DisplayRole):
                    return spec.label
        return None

    def flags(self, index: QModelIndex):
        if not index.isValid() or not (0 <= index.row() < len(self._records)):
            return Qt.NoItemFlags
        base = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        if self.column_key(index.column()) == "reject":
            status = self._status_codes.get(self.relative_path(index.row()) or "", "")
            if status != PhotoStatus.UNUSABLE.value:
                return base | Qt.ItemIsUserCheckable
            return Qt.ItemIsSelectable  # Non exploitable : verrouillé
        return base

    def setData(self, index: QModelIndex, value, role: int = Qt.EditRole) -> bool:
        """Chemin unique tableau + galerie + menu contextuel de la galerie."""
        if not index.isValid() or self.column_key(index.column()) != "reject":
            return False
        if not (0 <= index.row() < len(self._records)):
            return False
        if _role_value(role) != _role_value(Qt.CheckStateRole):
            return False
        record = self._records[index.row()]
        status = self._status_codes.get(record.relative_path)
        if status is None or status == PhotoStatus.UNUSABLE.value:
            return False
        rejected = _is_checked(value)
        new_status = PhotoStatus.REJECTED if rejected else PhotoStatus.TO_REVIEW
        if status == new_status.value:
            return False
        self.set_status_code(record.relative_path, new_status.value)
        self.rejectionToggled.emit(record.relative_path, rejected)
        return True

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        row = index.row()
        column = index.column()
        if not (0 <= row < len(self._records)) or not (0 <= column < len(self._columns)):
            return None
        if _role_value(role) == _role_value(Qt.TextAlignmentRole):
            return Qt.AlignCenter
        record = self._records[row]
        status = self._status_codes.get(record.relative_path, PhotoStatus.TO_REVIEW.value)
        column_key = self.column_key(column)
        if _role_value(role) == _role_value(Qt.CheckStateRole) and column_key == "reject":
            if status == PhotoStatus.UNUSABLE.value:
                return None
            return Qt.Checked if status == PhotoStatus.REJECTED.value else Qt.Unchecked
        if _role_value(role) == _role_value(Qt.DisplayRole):
            return self._display(record, column, status)
        if _role_value(role) == _role_value(Qt.UserRole) and column_key == "reject":
            return record.relative_path
        if _role_value(role) == _role_value(Qt.ToolTipRole) and column_key == "severity":
            return "; ".join(self._findings_by_photo.get(record.relative_path, []))
        return None

    def _display(self, record: PhotoRecord, column: int, status: str) -> str:
        spec = self.column_spec(column)
        if spec is None or spec.display is None:
            return ""
        return spec.display(self, record, status)


def _paint_disabled_checkbox(painter: QPainter, option, rect: QRect, checked: bool, radius: int) -> None:
    painter.setPen(QPen(QColor("#586070"), 1.4))
    painter.setBrush(QColor("#2a2d34"))
    painter.drawRoundedRect(rect, radius, radius)
    if checked:
        font = QFont(option.font)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("#9aa3b2"))
        painter.drawText(rect, Qt.AlignCenter, "✓")


class RejectColumnDelegate(QStyledItemDelegate):
    """Délégué dédié à la colonne « Rejeter » du tableau : dessin + clic/clavier.

    Indépendant du délégué natif Qt : la case est dessinée ici et toute la
    cellule est cliquable. La bascule passe par model.setData(CheckStateRole).
    """

    BOX = 20

    def sizeHint(self, option, index) -> QSize:
        return QSize(70, 30)

    @classmethod
    def box_rect(cls, cell: QRect) -> QRect:
        return QRect(
            cell.center().x() - cls.BOX // 2,
            cell.center().y() - cls.BOX // 2,
            cls.BOX,
            cls.BOX,
        )

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        if option.state & QStyle.State_Selected:
            painter.fillRect(option.rect, QColor("#24406e"))
        elif option.features & QStyleOptionViewItem.Alternate:
            painter.fillRect(option.rect, QColor("#1b1f26"))
        else:
            painter.fillRect(option.rect, QColor("#171a20"))
        rect = self.box_rect(option.rect)
        checkable = bool(index.flags() & Qt.ItemIsUserCheckable)
        checked = _is_checked(index.data(Qt.CheckStateRole))
        locked_view = model_lock_reason(index.model()) is not None
        if not checkable:
            if locked_view:
                _paint_disabled_checkbox(painter, option, rect, checked, 5)
            else:
                painter.setPen(QPen(QColor("#232730"), 1))
                painter.setBrush(QColor("#1b1e24"))
                painter.drawRoundedRect(rect, 5, 5)
                painter.setPen(QColor("#6b7280"))
                painter.drawText(rect, Qt.AlignCenter, "🔒")
        elif checked:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#ef4444"))
            painter.drawRoundedRect(rect, 5, 5)
            font = QFont(option.font)
            font.setBold(True)
            painter.setFont(font)
            painter.setPen(QColor("#ffffff"))
            painter.drawText(rect, Qt.AlignCenter, "✓")
        else:
            painter.setPen(QPen(QColor("#3a4150"), 1.4))
            painter.setBrush(QColor("#12141a"))
            painter.drawRoundedRect(rect, 5, 5)
        painter.restore()

    def editorEvent(self, event, model, option, index: QModelIndex) -> bool:
        if not index.isValid() or _index_column_key(index) != "reject":
            return False
        if not (index.flags() & Qt.ItemIsUserCheckable):
            return False
        kind = event.type()
        if kind == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton:
            if option.rect.contains(event.position().toPoint()):
                return self._toggle(model, index)
        if kind == QEvent.KeyPress and event.key() in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter):
            return self._toggle(model, index)
        return False

    @staticmethod
    def _toggle(model, index: QModelIndex) -> bool:
        checked = _is_checked(index.data(Qt.CheckStateRole))
        return model.setData(index, Qt.Unchecked if checked else Qt.Checked, Qt.CheckStateRole)


class PhotoFilterProxy(QSortFilterProxyModel):
    """Filtres par règle, niveau, groupe, attributs EXIF, statut,
    recherche et chemins masqués.

    Le rendu et la clé de tri de chaque colonne proviennent de la déclaration
    ``COLUMNS`` (tri numérique pour Dimensions, Focale, Ouverture, ISO et
    Vitesse, état de rejet pour « Rejeter », ordre de ``SEVERITY_ORDER`` pour
    « Niveau » sans constat en dernier). Tri stable partout : à clé égale,
    départage par le chemin relatif (unique) — l'ordre ne dépend jamais d'un
    rejet ou d'un filtre.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setDynamicSortFilter(True)
        self.rule_filter = ""
        self._severity_filter = ""
        self._severity_filter_code = ""
        self.camera_filter = ""
        self.focal_filter = ""
        self.orientation_filter = ""
        self.gps_filter = ""
        self.status_filter = ""
        self._search_filter = ""
        self._search_filter_cf = ""
        #: Groupe du profil du dataset : ``(critère, clé)`` ou ``None``
        #: (voir rules.profile).
        self.group_filter: tuple[str, object] | None = None
        self.focal_rounding_mm = DEFAULT_FOCAL_ROUNDING_MM
        #: Copies de doublons masquées après la décision de groupe.
        self.hidden_paths: frozenset[str] = frozenset()
        #: Motif du gel des cases de rejet : ``None`` (éditable), ``"duplicates"``
        #: (vue Doublons résolus), ``"prepared"`` (préparation terminée) ou
        #: ``"stale"`` (analyse obsolète).
        self.lock_reason: str | None = None

    def row_index(self, row: int) -> QModelIndex:
        """Index de ligne sur une colonne d'ancrage (indépendante du sens des colonnes)."""
        return self.index(row, 0)

    @property
    def rejections_locked(self) -> bool:
        """Propriété de compatibilité historique : ``lock_reason is not None``."""
        return self.lock_reason is not None

    @rejections_locked.setter
    def rejections_locked(self, locked: bool) -> None:
        self.set_lock_reason(LOCK_REASON_DUPLICATES if locked else None)

    @property
    def severity_filter(self) -> str:
        return self._severity_filter

    @severity_filter.setter
    def severity_filter(self, value: object) -> None:
        text = str(value or "")
        self._severity_filter = text
        self._severity_filter_code = _SEVERITY_BY_LABEL.get(text, text)

    @property
    def search_filter(self) -> str:
        return self._search_filter

    @search_filter.setter
    def search_filter(self, value: object) -> None:
        text = str(value or "")
        self._search_filter = text
        self._search_filter_cf = text.casefold()

    #: Noms de filtres gérés par filterAcceptsRow ; set_filter refuse les
    #: autres (une faute de frappe doit être visible, pas muette).
    _FILTER_NAMES = frozenset({
        "rule_filter", "severity_filter", "camera_filter", "focal_filter",
        "orientation_filter", "gps_filter", "status_filter", "search_filter",
        "group_filter", "focal_rounding_mm",
    })

    def set_filter(self, name: str, value: object) -> None:
        if name not in self._FILTER_NAMES:
            raise KeyError(
                f"Filtre inconnu : {name!r} (filtres gérés : {', '.join(sorted(self._FILTER_NAMES))})"
            )
        setattr(self, name, value)
        self._invalidate_rows()

    def _invalidate_rows(self) -> None:
        begin_change = getattr(self, "beginFilterChange", None)
        end_change = getattr(self, "endFilterChange", None)
        if callable(begin_change) and callable(end_change):
            begin_change()
            end_change()
        else:
            self.invalidateRowsFilter()

    def set_hidden_paths(self, paths) -> None:
        """Masque des copies (doublons rejetés) dans les vues filtrées."""
        hidden = frozenset(paths or ())
        if hidden == self.hidden_paths:
            return
        self.hidden_paths = hidden
        self._invalidate_rows()

    def set_lock_reason(self, reason: str | None) -> None:
        """Définit le motif de gel des cases de rejet (``None`` = éditable)."""
        normalized = str(reason) if reason else None
        if normalized == self.lock_reason:
            return
        self.lock_reason = normalized
        # Les flags sont interrogés au repeint : layoutChanged force les vues
        # à redemander flags() sans modifier les statuts du modèle source.
        self.layoutChanged.emit()

    def set_rejections_locked(self, locked: bool) -> None:
        """Compatibilité : gèle/dégèle la vue Doublons résolus."""
        if locked:
            self.set_lock_reason(LOCK_REASON_DUPLICATES)
        elif self.lock_reason == LOCK_REASON_DUPLICATES:
            self.set_lock_reason(None)

    def flags(self, index: QModelIndex):
        base = super().flags(index)
        if (
            self.lock_reason is not None
            and _index_column_key(index) == "reject"
        ):
            return base & ~Qt.ItemIsUserCheckable
        return base

    def setData(self, index: QModelIndex, value, role: int = Qt.EditRole) -> bool:
        if (
            self.lock_reason is not None
            and _index_column_key(index) == "reject"
            and _role_value(role) == _role_value(Qt.CheckStateRole)
        ):
            return False
        return super().setData(index, value, role)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if (
            self.lock_reason is not None
            and _index_column_key(index) == "reject"
            and _role_value(role) == _role_value(Qt.ToolTipRole)
        ):
            return lock_reason_tooltip(self.lock_reason)
        return super().data(index, role)

    def _sort_key(self, model, row: int, column: int):
        """Clé de tri directe issue de la déclaration sémantique de la colonne."""
        record = model.record(row)
        if record is None:
            return ""
        spec = _model_column_spec(model, column)
        if spec is not None and spec.sort_key is not None:
            return spec.sort_key(model, record, row)
        text = model.data(model.index(row, column), Qt.DisplayRole) or ""
        return str(text).casefold()

    def lessThan(self, left: QModelIndex, right: QModelIndex) -> bool:
        model = self.sourceModel()
        if model is None:
            return False
        column = left.column()
        lk = self._sort_key(model, left.row(), column)
        rk = self._sort_key(model, right.row(), column)
        if lk != rk:
            try:
                return lk < rk
            except TypeError:
                return str(lk) < str(rk)
        return (model.relative_path(left.row()) or "") < (model.relative_path(right.row()) or "")

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        model = self.sourceModel()
        if model is None:
            return False
        record = model.record(source_row)
        if record is None:
            return False
        if record.relative_path in self.hidden_paths:
            return False
        rules = (
            model.findings_for_path(record.relative_path)
            if hasattr(model, "findings_for_path")
            else model._findings_by_photo.get(record.relative_path, ())
        )
        status = model.status_code(record.relative_path)
        if self.rule_filter and self.rule_filter not in rules:
            return False
        if self._severity_filter:
            if not rules:
                return False
            severity = (
                model.severity_for_path(record.relative_path)
                if hasattr(model, "severity_for_path")
                else model._severity_by_photo.get(record.relative_path)
            )
            if severity != self._severity_filter_code:
                return False
        if self.group_filter is not None:
            kind, key = self.group_filter
            if group_key(record, kind, self.focal_rounding_mm) != key:
                return False
        if self.camera_filter:
            camera_key = normalize_text_key(record.camera_label or "—")
            if camera_key != normalize_text_key(self.camera_filter):
                return False
        if self.focal_filter:
            focal = f"{fr_number(record.focal_length_mm, 1)} mm" if record.focal_length_mm else "—"
            if focal != self.focal_filter:
                return False
        if self.orientation_filter:
            label = ORIENTATION_LABELS.get(
                record.orientation.value if record.orientation else "", "—"
            )
            if label != self.orientation_filter:
                return False
        if self.gps_filter:
            if (self.gps_filter == "oui") != bool(record.has_gps):
                return False
        if self.status_filter:
            if STATUS_GROUP_OF_CODE.get(status, status) != self.status_filter:
                return False
        if self._search_filter_cf and self._search_filter_cf not in record.relative_path.casefold():
            return False
        return True


class _DashboardValueLabel(QLabel):
    """Valeur de carte à retour à la ligne dont la hauteur minimale suit la largeur.

    Un ``QLabel`` avec ``wordWrap=True`` a un ``minimumSizeHint()`` d'une ligne :
    sans hauteur minimale explicite, le layout peut le comprimer et la seconde
    ligne est rognée silencieusement. On cale donc sa hauteur minimale sur
    ``heightForWidth()`` à chaque changement de largeur ou de texte.
    """

    def __init__(
        self,
        text: str = "",
        parent: QWidget | None = None,
        *,
        on_minimum_height_changed=None,
    ) -> None:
        super().__init__(text, parent)
        self.setWordWrap(True)
        self._on_minimum_height_changed = on_minimum_height_changed

    def sync_minimum_height(self) -> None:
        width = self.width()
        if width <= 0:
            return
        needed = self.heightForWidth(width)
        if needed > 0 and self.minimumHeight() != needed:
            self.setMinimumHeight(needed)
            if self._on_minimum_height_changed is not None:
                self._on_minimum_height_changed()

    def resizeEvent(self, event) -> None:  # noqa: N802 (API Qt)
        super().resizeEvent(event)
        self.sync_minimum_height()

    def setText(self, text: str) -> None:  # noqa: N802 (API Qt)
        super().setText(text)
        self.sync_minimum_height()


class DashboardWidget(QWidget):
    """Tableau de bord synthétique, en cartes statistiques."""

    group_requested = Signal(str, object, str)

    #: Infobulles statiques, indexées par la clé interne de chaque carte.
    _TOOLTIPS: dict[str, str] = {
        "total_files": (
            "Nombre total de fichiers présents directement à la racine du dossier "
            "(les sous-dossiers ne sont pas parcourus). Les fichiers non image sont "
            "ignorés."
        ),
        "images_supported": (
            "Photographies reconnues par l’analyse (formats décodables et formats "
            "RAW/HEIC lus par métadonnées). Les photographies illisibles sont "
            "verrouillées en « Non exploitable » et seront déplacées vers "
            "_Rejected/Unreadable/."
        ),
        "date_range": (
            "Étendue des dates de prise de vue EXIF (DateTimeOriginal), en séparant "
            "dates locales et dates avec fuseau horaire. Signale aussi les "
            "photographies sans date et les horloges suspectes (année ≤ 2000 ou "
            "date future)."
        ),
        "gps": (
            "Part des photographies disposant de coordonnées GPS exploitables. "
            "L’absence de GPS n’est pas une erreur ; les coordonnées invalides "
            "(ex. 0, 0) sont signalées à part."
        ),
        "volume": (
            "Taille cumulée des photographies analysées (y compris illisibles). "
            "Les fichiers non image sont ignorés."
        ),
        "formats": (
            "Répartition des photographies par format détecté, triée du plus "
            "fréquent au plus rare. Il est préférable d’éviter de mélanger "
            "plusieurs formats (ex. JPEG + RAW) dans un même lot. Cliquez sur "
            "un format pour filtrer la vue."
        ),
        "cameras": (
            "Nombre de boîtiers, d’objectifs et de groupes de focales distincts "
            "dans le jeu de photos. Des appareils ou des focales multiples "
            "imposent généralement des groupes d’étalonnage séparés dans Metashape "
            "et allongent le temps de calcul."
        ),
        "metadata": (
            "Photographies dont au moins l’appareil, la focale ou la date de prise "
            "de vue est lisible. GPS et exposition ne sont pas comptés."
        ),
        "findings": (
            "Signalements par règles d’analyse, répartis selon trois niveaux de "
            "gravité : « Problématique », « Avertissement » et « Attention ». "
            "Ces compteurs additionnent les signalements par photographie, un "
            "sous-ensemble de photographies ou l'ensemble du dataset."
        ),
    }

    _CARD_MARGINS: tuple[int, int, int, int] = (10, 6, 10, 6)
    _GRID_MARGINS: int = 8
    _GRID_SPACING: int = 8

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._last_size_hint: QSize | None = None
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        self.content = QWidget()
        grid = QGridLayout(self.content)
        # Marges égales à l'espacement des cartes : le fond sombre du contenu
        # forme une séparation identique autour des rangées et des colonnes.
        grid.setContentsMargins(
            self._GRID_MARGINS,
            self._GRID_MARGINS,
            self._GRID_MARGINS,
            self._GRID_MARGINS,
        )
        grid.setSpacing(self._GRID_SPACING)
        self.labels: dict[str, QLabel] = {}
        for position, (key, title) in enumerate((
            ("total_files", "Fichiers détectés"),
            ("images_supported", "Photographies analysées"),
            ("volume", "Volume des photographies analysées"),
            ("date_range", "Plage temporelle"),
            ("gps", "Couverture GPS"),
            ("formats", "Formats rencontrés"),
            ("cameras", "Appareils | objectifs | focales"),
            ("metadata", "Métadonnées présentes"),
            ("findings", "Signalements"),
        )):
            card = QFrame()
            card.setObjectName("statCard")
            tooltip = self._TOOLTIPS.get(key, "")
            card.setToolTip(tooltip)
            column = QVBoxLayout(card)
            column.setContentsMargins(*self._CARD_MARGINS)
            column.setSpacing(2)
            caption = QLabel(title)
            caption.setObjectName("statCaption")
            caption.setToolTip(tooltip)
            value = _DashboardValueLabel(
                "—", on_minimum_height_changed=self._sync_size_hint
            )
            value.setObjectName(f"dashboard_{key}")
            value.setProperty("statValue", True)
            value.setToolTip(tooltip)
            column.addWidget(caption)
            column.addWidget(value)
            grid.addWidget(card, position // 3, position % 3)
            self.labels[key] = value

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.scroll_area.setSizeAdjustPolicy(QAbstractScrollArea.AdjustToContents)
        self.scroll_area.setWidget(self.content)
        root.addWidget(self.scroll_area)
        formats_label = self.labels["formats"]
        formats_label.setTextFormat(Qt.RichText)
        formats_label.setOpenExternalLinks(False)
        formats_label.setTextInteractionFlags(Qt.LinksAccessibleByMouse)
        formats_label.linkActivated.connect(self._on_format_link)

    def sizeHint(self) -> QSize:  # noqa: N802 (API Qt)
        """Hauteur souhaitée = hauteur requise par la grille à la largeur courante."""
        content_layout = self.content.layout()
        content_width = self.content.width()
        if (
            content_layout is not None
            and content_layout.hasHeightForWidth()
            and content_width > 0
        ):
            height = content_layout.heightForWidth(content_width)
        else:
            height = self.content.sizeHint().height()
        own_layout = self.layout()
        if own_layout is not None:
            margins = own_layout.contentsMargins()
            height += margins.top() + margins.bottom()
        return QSize(self.content.sizeHint().width(), height)

    def _sync_size_hint(self) -> None:
        hint = self.sizeHint()
        if hint != self._last_size_hint:
            self._last_size_hint = hint
            # Différé : les changements surviennent pendant l'activation du
            # layout parent, qui ignorerait un updateGeometry() synchrone.
            QTimer.singleShot(0, self.updateGeometry)

    def resizeEvent(self, event) -> None:  # noqa: N802 (API Qt)
        super().resizeEvent(event)
        self._sync_size_hint()

    def clear(self) -> None:
        """Réinitialise les cartes du tableau de bord."""
        for label in self.labels.values():
            label.setText("—")

    def _on_format_link(self, href: str) -> None:
        fmt = unquote(href)
        if fmt:
            self.group_requested.emit("format", fmt, fmt)

    @staticmethod
    def _total_files_text(summary) -> str:
        """Nombre total de fichiers (détail gris des non-images ignorés)."""
        total = summary.total_files_detected
        ignored = summary.non_image_files_ignored
        if ignored <= 0:
            return str(total)
        plural = "s" if ignored > 1 else ""
        return (
            f"{total} <span style='color:#9aa3b2;'>"
            f"(dont {ignored} non image{plural} ignoré{plural})</span>"
        )

    def update_report(self, report: DatasetReport) -> None:
        summary = report.summary
        counts = report.counts_by_severity()
        rounding = report.analysis_config.get("analysis", {}).get(
            "focal_group_rounding_mm", DEFAULT_FOCAL_ROUNDING_MM
        )
        precomputed = get_precompute(report)
        groups = (
            precomputed.groups_all
            if precomputed is not None and precomputed.photo_count == len(report.photos)
            else build_groups(report.photos, rounding)
        )
        format_groups = groups["format"]
        format_entries = [
            (group.label, group.count)
            for group in format_groups
            if group.key is not None
        ]
        missing_format = sum(
            group.count for group in format_groups if group.key is None
        )
        if len(format_entries) == 1 and missing_format == 0:
            name, count = format_entries[0]
            formats_text = f"{html_escape(name)} ({count})"
        else:
            formats_text = ", ".join(
                f'<a href="{quote(name, safe="")}" '
                f'style="color:#ffffff; text-decoration:none;">'
                f"{html_escape(name)} ({count})</a>"
                for name, count in format_entries
            ) or "—"
        camera_count = sum(1 for g in groups["camera"] if g.key is not None)
        lens_count = sum(1 for g in groups["lens"] if g.key is not None)
        focal_keys = {g.key for g in groups["focal"] if g.key is not None}
        if not focal_keys:
            focal_text = (
                ", <span style='color:#9aa3b2;'>focale non renseignée</span>"
            )
        elif len(focal_keys) == 1:
            focal_text = f", focale {fr_number(next(iter(focal_keys)))} mm"
        else:
            focal_text = (
                f", <span style='color:#f59e0b;'>"
                f"{len(focal_keys)} focales (mixtes)</span>"
            )
        with_exif = sum(1 for p in report.photos if has_summary_metadata(p))
        self.labels["total_files"].setText(self._total_files_text(summary))
        supported_text = str(summary.images_supported)
        if summary.unreadable_files > 0:
            count = summary.unreadable_files
            plural = "s" if count > 1 else ""
            supported_text += (
                f" <span style='color:#ef4444;'>"
                f"(dont {count} illisible{plural})</span>"
            )
        self.labels["images_supported"].setText(supported_text)
        self.labels["date_range"].setText(format_time_range(report.photos))
        total_photos = len(report.photos)
        gps_groups = {g.key: g.count for g in groups["gps"]}
        gps_ok = gps_groups.get("usable", 0)
        gps_incomplete = gps_groups.get("incomplete", 0)
        if gps_ok == 0 and gps_incomplete == 0:
            gps_text = "<span style='color:#9aa3b2;'>Aucune</span>"
        else:
            percent = round(gps_ok * 100 / total_photos)
            if gps_incomplete == 0:
                gps_text = f"{gps_ok} / {total_photos} ({percent}\u00a0%)"
            else:
                plural = "s" if gps_incomplete > 1 else ""
                gps_text = (
                    f"{gps_ok} "
                    f"<span style='color:#f59e0b;'>"
                    f"(+ {gps_incomplete} invalide{plural})</span> / {total_photos} "
                    f"({percent}\u00a0%)"
                )
        self.labels["gps"].setText(gps_text)
        self.labels["volume"].setText(fr_volume(summary.total_volume_bytes))
        self.labels["formats"].setText(formats_text)
        camera_text = (
            f"{camera_count} appareil"
            + ("s" if camera_count > 1 else "")
        )
        lens_text = (
            f"{lens_count} objectif"
            + ("s" if lens_count > 1 else "")
        )
        self.labels["cameras"].setText(
            f"{camera_text}, {lens_text}" + focal_text
        )
        percent = round(with_exif * 100 / total_photos) if total_photos else 0
        self.labels["metadata"].setText(
            f"{with_exif} / {total_photos} photographies ({percent} %)"
        )
        finding_levels = tuple(
            level for level in SEVERITY_ORDER if level != Severity.INFORMATION.value
        )

        parts = []
        last_index = len(finding_levels) - 1
        for index, level in enumerate(finding_levels):
            count = counts.get(level, 0)
            label = SEVERITY_LABELS[level]
            color = "#6b7280" if count == 0 else SEVERITY_COLORS.get(level, "#e8eaf0")
            separator = "," if index < last_index else ""
            parts.append(
                f"<span style='color:{color};'>{label} : {count}{separator}</span>"
            )

        self.labels["findings"].setText(" ".join(parts))


class FilterBar(QWidget):
    """Barre de filtres partagée (table, galerie, frise et carte GPS)."""

    #: Plafonds individuels (px logiques) : bornent la largeur de la barre pour
    #: un écran 1280 px ; un texte plus long est élidé dans le champ fermé.
    _COMBO_MAX_WIDTHS: dict[str, int] = {
        "rule": 190,
        "severity": 125,
        "camera": 150,
        "focal": 115,
        "orientation": 132,
        "gps": 68,
        "status": 133,
    }
    #: Marge horizontale ajoutée au texte le plus long pour le popup.
    _POPUP_TEXT_MARGIN = 24
    #: Plafond de largeur du popup (px logiques).
    _POPUP_MAX_WIDTH = 520

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.rule = IdleTextComboBox("Règle")
        self.severity = IdleTextComboBox("Niveau")
        self.camera = IdleTextComboBox("Appareil")
        self.focal = IdleTextComboBox("Focale")
        self.orientation = IdleTextComboBox("Orientation")
        self.gps = IdleTextComboBox("GPS")
        self.status = IdleTextComboBox("Statut")
        self.search = QLineEdit()
        self.search.setPlaceholderText("Rechercher un fichier…")
        self.search.setClearButtonEnabled(True)
        for key, combo, placeholder in (
            ("rule", self.rule, "Règle"),
            ("severity", self.severity, "Niveau"),
            ("camera", self.camera, "Appareil"),
            ("focal", self.focal, "Focale"),
            ("orientation", self.orientation, "Orientation"),
            ("gps", self.gps, "GPS"),
            ("status", self.status, "Statut"),
        ):
            text = f"{placeholder} : tous"
            combo.addItem(text, "")
            combo.setProperty("placeholder", text)
            combo.setMaximumWidth(self._COMBO_MAX_WIDTHS[key])
            layout.addWidget(combo)
        self.gps.addItem("Oui", "oui")
        self.gps.addItem("Non", "non")
        self._combos = (
            self.rule, self.severity, self.camera, self.focal,
            self.orientation, self.gps, self.status,
        )
        for combo in self._combos:
            self._fit_popup_width(combo)
        self.reset_button = QPushButton("Réinitialiser")
        self.reset_button.setToolTip(
            "Annule les filtres déroulants actifs. "
            "La recherche et les cases cochées dans la colonne « Rejeter » "
            "ne sont pas modifiées."
        )
        self.reset_button.setProperty("filterActive", False)
        self.reset_button.setEnabled(False)
        self.reset_button.clicked.connect(self.reset_filters)
        for combo in self._combos:
            combo.currentIndexChanged.connect(self._sync_reset_button)
        layout.addWidget(self.reset_button)
        layout.addWidget(self.search, 1)

    def reset_filters(self) -> None:
        """Remet les sept listes déroulantes sur leur entrée « tous ».

        Ne touche ni à la recherche (elle a sa propre croix) ni au filtre de
        groupe du profil (il a sa pastille). Chaque combo modifié émet
        currentIndexChanged : le proxy se met à jour par les connexions
        existantes de ResultsPanel, sans que FilterBar le connaisse.
        """
        for combo in self._combos:
            combo.setCurrentIndex(0)

    def _sync_reset_button(self, *_args) -> None:
        """Grisé tant qu'aucune des sept listes n'est active (hors recherche
        et groupe) : sert d'indicateur visuel de filtrage par ces listes.

        La propriété dynamique ``filterActive`` passe à vrai dès qu'une liste
        filtre : le texte du bouton devient blanc semi-gras (feuille de style).
        """
        active = any(bool(combo.currentData() or "") for combo in self._combos)
        self.reset_button.setEnabled(active)
        if bool(self.reset_button.property("filterActive")) != active:
            self.reset_button.setProperty("filterActive", active)
            style = self.reset_button.style()
            if style is not None:
                style.unpolish(self.reset_button)
                style.polish(self.reset_button)
            self.reset_button.update()

    def populate(
        self, records, findings=None, hidden_paths=(), duplicate_resolved=False
    ) -> None:
        """Remplit les listes déroulantes sans rafale d'invalidations du proxy."""
        previous = {combo: combo.currentData() for combo in self._combos}
        for combo in self._combos:
            combo.blockSignals(True)
        try:
            self._populate_combos(records, findings, hidden_paths, duplicate_resolved)
        finally:
            for combo in self._combos:
                combo.blockSignals(False)
        self._sync_reset_button()
        for combo in self._combos:
            if combo.currentData() != previous[combo]:
                combo.currentIndexChanged.emit(combo.currentIndex())

    def _populate_combos(
        self, records, findings=None, hidden_paths=(), duplicate_resolved=False
    ) -> None:
        def refill(combo, values, labels=None, sort_key=None, sort=True):
            current = combo.currentData()
            combo.clear()
            combo.addItem(combo.property("placeholder") or "Tous", "")
            items = sorted(values, key=sort_key) if sort else values
            for value in items:
                combo.addItem(labels.get(value, value) if labels else value, value)
            index = combo.findData(current)
            combo.setCurrentIndex(index if index >= 0 else 0)

        self._refill_rules(findings, hidden_paths, duplicate_resolved)
        refill(self.severity, reversed(SEVERITY_ORDER), dict(SEVERITY_LABELS), sort=False)
        # Un seul choix par appareil : la clé normalisée fusionne les variantes
        # de casse et le libellé affiché est celui de la première photo.
        camera_labels: dict[str, str] = {}
        for r in records:
            if r.camera_label:
                camera_labels.setdefault(
                    normalize_text_key(r.camera_label), r.camera_label
                )
        camera_values = set(camera_labels.values())
        if any(not r.camera_label for r in records):
            camera_values.add("—")
        refill(self.camera, camera_values, {"—": "Aucun appareil"})
        focal_values: dict[str, float] = {}
        for r in records:
            if r.focal_length_mm:
                label = f"{fr_number(r.focal_length_mm, 1)} mm"
                focal_values.setdefault(label, float(r.focal_length_mm))
        if any(not r.focal_length_mm for r in records):
            focal_values["—"] = float("-inf")
        refill(self.focal, focal_values, {"—": "Non renseignée"}, sort_key=focal_values.__getitem__)
        orientation_values = {
            ORIENTATION_LABELS.get(r.orientation.value, r.orientation.value)
            for r in records if r.orientation
        }
        if any(not r.orientation for r in records):
            orientation_values.add("—")
        refill(self.orientation, orientation_values, {"—": "Non renseignée"})
        current = self.status.currentData()
        self.status.clear()
        self.status.addItem(self.status.property("placeholder") or "Statut : tous", "")
        for key in ("conserved", "rejected", "unusable"):
            self.status.addItem(STATUS_GROUP_LABELS[key], key)
        index = self.status.findData(current)
        self.status.setCurrentIndex(index if index >= 0 else 0)
        for combo in self._combos:
            self._fit_popup_width(combo)

    @classmethod
    def _fit_popup_width(cls, combo: IdleTextComboBox) -> None:
        """Élargit le popup au texte de son item le plus long (plafonné).

        Le champ fermé peut être plafonné sans que le menu déroulant tronque
        les libellés (``GPS : tous``, ``Non renseignée``, noms d'appareils…).
        """
        # La feuille de style (police 10 pt) n'est appliquée qu'au polish : sans
        # cela, populate() avant affichage mesure la police par défaut (9 pt).
        combo.ensurePolished()
        metrics = QFontMetrics(combo.font())
        widest = max(
            (metrics.horizontalAdvance(combo.itemText(i)) for i in range(combo.count())),
            default=0,
        )
        combo.view().setMinimumWidth(
            min(widest + cls._POPUP_TEXT_MARGIN, cls._POPUP_MAX_WIDTH) if widest else 0
        )

    #: Sections de la liste « Règle » (constats de profil exclus).
    _RULE_SECTIONS = (("photo", "Anomalies de photo"), ("subset", "Constats de lot"))

    def _refill_rules(self, findings, hidden_paths=(), duplicate_resolved=False) -> None:
        """Liste « Règle » : sections, libellés français, effectifs."""
        hidden = frozenset(hidden_paths)
        photos_by_rule: dict[str, set[str]] = {}
        for finding in findings or ():
            affected = set(finding.affected_files) - hidden
            if affected:
                photos_by_rule.setdefault(finding.rule_id, set()).update(affected)
        current = self.rule.currentData()
        self.rule.clear()
        self.rule.addItem(self.rule.property("placeholder") or "Règle : tous", "")
        ordered = ordered_rule_ids(photos_by_rule)
        rule_model = self.rule.model()
        for category_value, title in self._RULE_SECTIONS:
            category = RuleCategory(category_value)
            rule_ids = [
                r for r in ordered if rule_category(r) is category and photos_by_rule[r]
            ]
            if not rule_ids:
                continue
            self.rule.addItem(title, None)
            header = rule_model.item(self.rule.count() - 1) if hasattr(rule_model, "item") else None
            if header is not None:
                header.setFlags(Qt.NoItemFlags)
                header_font = QFont(self.rule.font())
                header_font.setBold(True)
                header.setFont(header_font)
                header.setForeground(QColor("#8a93a6"))
            for rule_id in rule_ids:
                count = len(photos_by_rule[rule_id])
                if duplicate_resolved and rule_id == "duplicate_exact":
                    text = f"{rule_label(rule_id)} — originaux ({count})"
                else:
                    text = f"{rule_label(rule_id)} ({count})"
                self.rule.addItem(text, rule_id)
        index = self.rule.findData(current)
        self.rule.setCurrentIndex(index if index >= 0 else 0)


# --------------------------------------------------------------------------
# Galerie de vignettes
# --------------------------------------------------------------------------
_STATUS_COLORS_BY_LABEL = {
    STATUS_GROUP_LABELS["conserved"]: "#22c55e",
    STATUS_GROUP_LABELS["rejected"]: "#ef4444",
    STATUS_GROUP_LABELS["unusable"]: "#6b7280",
}

_THUMB_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
_TIFF_SUFFIXES = {".tif", ".tiff"}


class _PhotoCardDelegate(QStyledItemDelegate):
    """Carte photo : vignette, case « Rejeter », nom, badges statut/niveau."""

    CARD_SIZE = QSize(200, 244)
    THUMB_HEIGHT = 150

    def __init__(self, gallery: PhotoGalleryView) -> None:
        super().__init__(gallery)
        self._gallery = gallery

    def sizeHint(self, option, index) -> QSize:
        return self.CARD_SIZE

    @staticmethod
    def checkbox_rect(option_rect: QRect) -> QRect:
        return QRect(option_rect.left() + 16, option_rect.top() + 16, 22, 22)

    def _thumbnail_placeholder(self, relative_path: str, fmt: str) -> str:
        if self._gallery.thumbnail_supported(relative_path):
            message = "Échec de lecture"
        elif self._gallery.thumbnail_suffix(relative_path) in _TIFF_SUFFIXES:
            message = "Aperçu TIFF non pris en charge"
        else:
            message = "Format non supporté"
        return f"{fmt}\n{message}" if fmt else message

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        rect = option.rect.adjusted(6, 6, -6, -6)
        selected = bool(option.state & QStyle.State_Selected)
        painter.setPen(QPen(QColor("#3b82f6" if selected else "#2a2e38"), 1.5 if selected else 1))
        painter.setBrush(QColor("#232833" if selected else "#1d2027"))
        painter.drawRoundedRect(rect, 10, 10)
        thumb_rect = QRect(rect.left() + 10, rect.top() + 10, rect.width() - 20, self.THUMB_HEIGHT)
        relative_path = _sibling_display_text(index, "file")
        fmt = _sibling_display_text(index, "format")
        pixmap = self._gallery.thumbnail(relative_path)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(thumb_rect), 8, 8)
        painter.setClipPath(clip)
        if pixmap is not None and not pixmap.isNull():
            scaled = pixmap.scaled(
                thumb_rect.size(), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation
            )
            painter.drawPixmap(
                thumb_rect.left() + (thumb_rect.width() - scaled.width()) // 2,
                thumb_rect.top() + (thumb_rect.height() - scaled.height()) // 2,
                scaled,
            )
        else:
            painter.fillRect(thumb_rect, QColor("#12141a"))
            painter.setPen(QColor("#6b7280"))
            painter.drawText(
                thumb_rect,
                Qt.AlignCenter,
                self._thumbnail_placeholder(relative_path, fmt),
            )
        painter.setClipping(False)
        cb = self.checkbox_rect(option.rect)
        checkable = bool(index.flags() & Qt.ItemIsUserCheckable)
        checked = _is_checked(index.data(Qt.CheckStateRole))
        locked_view = model_lock_reason(index.model()) is not None
        if not checkable:
            if locked_view:
                _paint_disabled_checkbox(painter, option, cb, checked, 6)
            else:
                painter.setPen(QPen(QColor("#232730"), 1))
                painter.setBrush(QColor("#1b1e24"))
                painter.drawRoundedRect(cb, 6, 6)
                painter.setPen(QColor("#6b7280"))
                painter.drawText(cb, Qt.AlignCenter, "🔒")
        elif checked:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#ef4444"))
            painter.drawRoundedRect(cb, 6, 6)
            painter.setPen(QColor("#ffffff"))
            font = QFont(option.font)
            font.setBold(True)
            painter.setFont(font)
            painter.drawText(cb, Qt.AlignCenter, "✓")
        else:
            painter.setPen(QPen(QColor("#3a4150"), 1))
            painter.setBrush(QColor(18, 20, 26, 210))
            painter.drawRoundedRect(cb, 6, 6)
        name_rect = QRect(rect.left() + 10, thumb_rect.bottom() + 8, rect.width() - 20, 18)
        painter.setPen(QColor("#e8eaf0"))
        painter.setFont(option.font)
        elided = option.fontMetrics.elidedText(relative_path, Qt.ElideMiddle, name_rect.width())
        painter.drawText(name_rect, Qt.AlignLeft | Qt.AlignVCenter, elided)
        status_label = _sibling_display_text(index, "status")
        severity_label = _sibling_display_text(index, "severity")
        badge_y = name_rect.bottom() + 4
        x = rect.left() + 10
        small = QFont(option.font)
        small.setPointSizeF(max(option.font.pointSizeF() - 1.5, 7.0))
        painter.setFont(small)
        metrics = painter.fontMetrics()
        for text, color in (
            (status_label, _STATUS_COLORS_BY_LABEL.get(status_label, "#6b7280")),
            (
                severity_label if severity_label not in ("", "\u2014") else "",
                SEVERITY_COLORS.get(SEVERITY_LABELS_inverse(severity_label), "#9aa3b2"),
            ),
        ):
            if not text:
                continue
            width = metrics.horizontalAdvance(text) + 14
            badge = QRect(x, badge_y, width, 18)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(color))
            painter.drawRoundedRect(badge, 9, 9)
            painter.setPen(QColor("#12141a"))
            painter.drawText(badge, Qt.AlignCenter, text)
            x += width + 6
        painter.restore()

    def editorEvent(self, event, model, option, index: QModelIndex) -> bool:
        kind = event.type()
        if kind == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton:
            if self.checkbox_rect(option.rect).contains(event.position().toPoint()):
                if not (index.flags() & Qt.ItemIsUserCheckable):
                    return False
                return self._toggle(model, index)
        if kind == QEvent.KeyPress and event.key() in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter):
            if self._toggle(model, index):
                return True
        return super().editorEvent(event, model, option, index)

    @staticmethod
    def _toggle(model, index: QModelIndex) -> bool:
        if not (index.flags() & Qt.ItemIsUserCheckable):
            return False
        checked = _is_checked(index.data(Qt.CheckStateRole))
        return model.setData(index, Qt.Unchecked if checked else Qt.Checked, Qt.CheckStateRole)


class PhotoGalleryView(QListView):
    """Galerie de vignettes avec case « Rejeter » et menu contextuel.

    La sélection multiple est native (``ExtendedSelection``) : le menu
    contextuel préserve la sélection si la carte cliquée en fait partie et
    n'affiche que les actions de lot (``rejectionRequested``) en sélection
    multiple ; en sélection unique, le menu carte agit sur la photographie
    cliquée.

    Après une préparation, les fichiers ont été renommés ou déplacés mais le
    rapport reste immuable : ``_path_overrides`` traduit la clé d'analyse en
    emplacement courant, uniquement pour l'affichage (relative_path est
    la seule clé d'identification).
    """

    showInTableRequested = Signal(str)
    showInTimelineRequested = Signal(str)
    showInGpsMapRequested = Signal(str)
    selectionChanged = Signal(list)
    rejectionRequested = Signal(list, bool)

    _CACHE_LIMIT = 800
    _THUMB_SIZE = QSize(180, 150)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setViewMode(QListView.IconMode)
        self.setResizeMode(QListView.Adjust)
        self.setMovement(QListView.Static)
        self.setSpacing(6)
        self.setUniformItemSizes(True)
        self.setSelectionMode(QListView.ExtendedSelection)
        self.setWordWrap(False)
        self._delegate = _PhotoCardDelegate(self)
        self.setItemDelegate(self._delegate)
        self._source_path: Path | None = None
        self._thumb_cache: OrderedDict[str, QPixmap] = OrderedDict()
        self._path_overrides: dict[str, str] = {}
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)

    def setModel(self, model) -> None:
        super().setModel(model)
        reject_column = _model_column_index(model, "reject") if model is not None else None
        if reject_column is not None:
            # Chaque carte est l'index de la colonne « Rejeter » : flags et
            # CheckStateRole portent l'état de rejet de la photo.
            self.setModelColumn(reject_column)
        selection = self.selectionModel()
        if selection is not None:
            selection.selectionChanged.connect(self._on_selection_changed)

    def _on_selection_changed(self, *_args) -> None:
        self.selectionChanged.emit(self.selected_paths())

    @staticmethod
    def _path_of_index(index: QModelIndex) -> str:
        if not index.isValid():
            return ""
        return _sibling_display_text(index, "file")

    @staticmethod
    def _status_code_for_index(index: QModelIndex, model) -> str:
        relative_path = PhotoGalleryView._path_of_index(index)
        source_model = model
        source_model_fn = getattr(model, "sourceModel", None)
        if callable(source_model_fn):
            source_model = source_model_fn()
        status_fn = getattr(source_model, "status_code", None)
        if relative_path and callable(status_fn):
            return str(status_fn(relative_path))
        if not (index.flags() & Qt.ItemIsUserCheckable):
            return PhotoStatus.UNUSABLE.value
        return (
            PhotoStatus.REJECTED.value
            if _is_checked(index.data(Qt.CheckStateRole))
            else PhotoStatus.TO_REVIEW.value
        )

    def selected_paths(self) -> list[str]:
        selection = self.selectionModel()
        if selection is None or self.model() is None:
            return []
        paths: list[str] = []
        seen_rows: set[int] = set()
        for index in sorted(selection.selectedIndexes(), key=lambda idx: idx.row()):
            if index.row() in seen_rows:
                continue
            seen_rows.add(index.row())
            path = self._path_of_index(index)
            if path:
                paths.append(path)
        return paths

    @staticmethod
    def _is_safe_relative(rel: str) -> bool:
        if not isinstance(rel, str) or not rel.strip() or rel.startswith(("/", "\\")):
            return False
        normalized = rel.replace("\\", "/")
        win_path = PureWindowsPath(normalized)
        if win_path.drive or win_path.root:
            return False
        parts = normalized.split("/")
        return not any(part in ("", ".", "..") for part in parts)

    def set_source_path(self, path) -> None:
        """Racine du dataset (fournie par le rapport en fin d'analyse)."""
        self._source_path = Path(path) if path is not None else None
        self._path_overrides = {}
        self._thumb_cache.clear()
        self.viewport().update()

    def set_path_overrides(self, overrides: Mapping[str, str]) -> None:
        """Après préparation : clé d'analyse → emplacement disque courant."""
        safe: dict[str, str] = {}
        for key, target in overrides.items():
            if not self._is_safe_relative(target):
                raise ValueError(f"Chemin de vignette hors dataset interdit : {target!r}")
            safe[key] = target
        self._path_overrides = safe
        self._thumb_cache.clear()
        self.viewport().update()

    def thumbnail_suffix(self, relative_path: str) -> str:
        """Extension minuscule du chemin résolu, ou ``""`` si vide ou non sûr."""
        if not relative_path:
            return ""
        current = self._path_overrides.get(relative_path, relative_path)
        if not self._is_safe_relative(current):
            return ""
        return Path(current).suffix.lower()

    def thumbnail_supported(self, relative_path: str) -> bool:
        """Vrai si le chemin résolu a une extension d'aperçu prise en charge."""
        return self.thumbnail_suffix(relative_path) in _THUMB_SUFFIXES

    def _store_thumbnail(self, relative_path: str, pixmap: QPixmap) -> None:
        self._thumb_cache[relative_path] = pixmap
        self._thumb_cache.move_to_end(relative_path)
        while len(self._thumb_cache) > self._CACHE_LIMIT:
            self._thumb_cache.popitem(last=False)

    def thumbnail(self, relative_path: str) -> QPixmap | None:
        if not relative_path or self._source_path is None:
            return None
        if relative_path in self._thumb_cache:
            self._thumb_cache.move_to_end(relative_path)
            return self._thumb_cache[relative_path]
        if not self.thumbnail_supported(relative_path):
            # Extension non prise en charge : absence d'aperçu définitive, mise en cache.
            pixmap = QPixmap()
            self._store_thumbnail(relative_path, pixmap)
            return pixmap
        current = self._path_overrides.get(relative_path, relative_path)
        reader = QImageReader(str(self._source_path / current))
        reader.setAutoTransform(True)
        target = self._THUMB_SIZE
        size_fn = getattr(reader, "size", None)
        transform_fn = getattr(reader, "transformation", None)
        if callable(size_fn):
            raw_size = size_fn()
            if raw_size.isValid():
                swap = False
                if callable(transform_fn):
                    swap = bool(transform_fn() & QImageIOHandler.TransformationRotate90)
                box = self._THUMB_SIZE.transposed() if swap else self._THUMB_SIZE
                target = raw_size.scaled(box, Qt.KeepAspectRatioByExpanding)
        reader.setScaledSize(target)
        image = reader.read()
        if image.isNull():
            # Erreur d'E/S ou contenu illisible : pas de cache négatif, nouvel essai possible.
            return QPixmap()
        pixmap = QPixmap.fromImage(image)
        self._store_thumbnail(relative_path, pixmap)
        return pixmap

    @staticmethod
    def _record_for_index(index: QModelIndex, model):
        """Retourne le ``PhotoRecord`` source sous ``index`` (ou ``None``)."""
        source_index = index
        map_to_source = getattr(model, "mapToSource", None)
        if callable(map_to_source):
            source_index = map_to_source(index)
        source_model = model
        source_model_fn = getattr(model, "sourceModel", None)
        if callable(source_model_fn):
            source_model = source_model_fn()
        record_fn = getattr(source_model, "record", None)
        if not source_index.isValid() or not callable(record_fn):
            return None
        return record_fn(source_index.row())

    @classmethod
    def _photo_has_original_date(cls, index: QModelIndex, model) -> bool:
        """Vrai si la photo sous l'index possède une date d'origine exploitable."""
        record = cls._record_for_index(index, model)
        return bool(
            record is not None and getattr(record, "datetime_original", None) is not None
        )

    @classmethod
    def _photo_has_valid_gps(cls, index: QModelIndex, model) -> bool:
        """Vrai si la photo sous l'index possède des coordonnées GPS projetables."""
        record = cls._record_for_index(index, model)
        if record is None or not getattr(record, "has_gps", False):
            return False
        gps = getattr(record, "gps", None)
        return bool(
            gps is not None and is_valid_lat_lon(gps.latitude, gps.longitude)
        )

    def _resolved_photo_candidate(self, relative_path: str) -> Path | None:
        """Chemin disque courant (avec override) si le chemin relatif est sûr."""
        if self._source_path is None or not relative_path:
            return None
        current = self._path_overrides.get(relative_path, relative_path)
        if not self._is_safe_relative(current):
            return None
        return self._source_path / current

    def _resolved_photo_path(self, relative_path: str) -> Path | None:
        """Chemin disque courant de la photo, ou None s'il est inouvrable."""
        candidate = self._resolved_photo_candidate(relative_path)
        if candidate is None:
            return None
        try:
            if not candidate.is_file():
                return None
        except OSError:
            return None
        return candidate

    def _resolved_photo_folder(self, relative_path: str) -> Path | None:
        """Dossier de destination courant de la photo, ou None s'il est introuvable."""
        candidate = self._resolved_photo_candidate(relative_path)
        if candidate is None:
            return None
        folder = candidate.parent
        try:
            if not folder.is_dir():
                return None
        except OSError:
            return None
        return folder

    def _open_photo(self, path: Path) -> None:
        """Ouvre la photographie dans l'application associée par le système."""
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            QMessageBox.warning(
                self,
                "Ouvrir la photographie",
                f"Impossible d'ouvrir la photographie :\n{path}",
            )

    def _open_destination_folder(self, folder: Path) -> None:
        """Ouvre le dossier contenant la photo dans l'explorateur système."""
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
            QMessageBox.warning(
                self,
                "Ouvrir le dossier de destination",
                f"Impossible d'ouvrir le dossier :\n{folder}",
            )

    def _show_multi_selection_menu(
        self, model, selected_pairs: list[tuple[str, str]], pos: QPoint
    ) -> None:
        """Menu d'actions de lot pour une sélection multiple de cartes."""
        mutable_pairs = [
            (path, status)
            for path, status in selected_pairs
            if status != PhotoStatus.UNUSABLE.value
        ]
        mutable_paths = [path for path, _status in mutable_pairs]
        has_rejected = any(
            status == PhotoStatus.REJECTED.value for _path, status in mutable_pairs
        )
        has_not_rejected = any(
            status != PhotoStatus.REJECTED.value for _path, status in mutable_pairs
        )
        lock_reason = model_lock_reason(model)
        menu = QMenu(self)
        try:
            menu.setStyleSheet(CONTEXT_MENU_QSS)
            if not mutable_paths:
                locked = menu.addAction("Non exploitable — état verrouillé")
                locked.setEnabled(False)
            else:
                if has_not_rejected:
                    if lock_reason is not None:
                        frozen = menu.addAction(lock_reason_menu_label(lock_reason))
                        frozen.setEnabled(False)
                        frozen.setToolTip(lock_reason_tooltip(lock_reason))
                    else:
                        reject_action = menu.addAction(
                            f"Rejeter la sélection ({len(mutable_paths)})"
                        )
                        reject_action.triggered.connect(
                            lambda _checked=False, paths=list(mutable_paths): (
                                self.rejectionRequested.emit(paths, True)
                            )
                        )
                if has_rejected:
                    keep_action = menu.addAction(
                        f"Conserver la sélection ({len(mutable_paths)})"
                    )
                    if lock_reason not in (None, LOCK_REASON_DUPLICATES):
                        keep_action.setEnabled(False)
                        keep_action.setToolTip(lock_reason_tooltip(lock_reason))
                    else:
                        keep_action.triggered.connect(
                            lambda _checked=False, paths=list(mutable_paths): (
                                self.rejectionRequested.emit(paths, False)
                            )
                        )
            menu.exec(self.viewport().mapToGlobal(pos))
        finally:
            menu.deleteLater()

    def _show_context_menu(self, pos: QPoint) -> None:
        index = self.indexAt(pos)
        if not index.isValid():
            return
        model = self.model()
        if model is None:
            return
        selection = self.selectionModel()
        if selection is not None:
            if not selection.isSelected(index):
                selection.select(index, QItemSelectionModel.ClearAndSelect)
            selection.setCurrentIndex(index, QItemSelectionModel.NoUpdate)
        selected_indexes: list[QModelIndex] = []
        if selection is not None:
            selected_indexes = sorted(
                selection.selectedIndexes(), key=lambda idx: idx.row()
            )
        if len({idx.row() for idx in selected_indexes}) > 1:
            selected_pairs: list[tuple[str, str]] = []
            seen_rows: set[int] = set()
            for selected_index in selected_indexes:
                if selected_index.row() in seen_rows:
                    continue
                seen_rows.add(selected_index.row())
                path = self._path_of_index(selected_index)
                if path:
                    selected_pairs.append(
                        (path, self._status_code_for_index(selected_index, model))
                    )
            self._show_multi_selection_menu(model, selected_pairs, pos)
            return
        persistent = QPersistentModelIndex(index)
        checkable = bool(index.flags() & Qt.ItemIsUserCheckable)
        lock_reason = model_lock_reason(model)
        rejected = _is_checked(index.data(Qt.CheckStateRole))
        relative_path = self._path_of_index(index)
        menu = QMenu(self)
        menu.setStyleSheet(CONTEXT_MENU_QSS)
        if not checkable:
            if lock_reason is not None:
                locked = menu.addAction(lock_reason_menu_label(lock_reason))
                locked.setToolTip(lock_reason_tooltip(lock_reason))
            else:
                locked = menu.addAction("Non exploitable — état verrouillé")
            locked.setEnabled(False)
        else:
            selection_label = (
                "Conserver la sélection (1)" if rejected else "Rejeter la sélection (1)"
            )
            action = menu.addAction(selection_label)
            if lock_reason is not None:
                action.setEnabled(False)
                action.setToolTip(lock_reason_tooltip(lock_reason))
            else:
                def _apply(_checked=False, p_idx=persistent) -> None:
                    if not p_idx.isValid():
                        return
                    idx = QModelIndex(p_idx)
                    if not (idx.flags() & Qt.ItemIsUserCheckable):
                        return
                    current = _is_checked(idx.data(Qt.CheckStateRole))
                    model.setData(
                        idx,
                        Qt.Unchecked if current else Qt.Checked,
                        Qt.CheckStateRole,
                    )

                action.triggered.connect(_apply)
        menu.addSeparator()
        open_path = self._resolved_photo_path(relative_path)
        open_action = menu.addAction("Ouvrir la photographie")
        if open_path is None:
            open_action.setEnabled(False)
            open_action.setToolTip("Fichier introuvable ou chemin invalide")
        else:
            open_action.triggered.connect(
                lambda _checked=False, photo_path=open_path: self._open_photo(photo_path)
            )
        folder_path = self._resolved_photo_folder(relative_path)
        folder_action = menu.addAction("Ouvrir le dossier de destination")
        if folder_path is None:
            folder_action.setEnabled(False)
            folder_action.setToolTip("Dossier introuvable ou chemin invalide")
        else:
            folder_action.triggered.connect(
                lambda _checked=False, folder=folder_path: self._open_destination_folder(
                    folder
                )
            )
        menu.addSeparator()
        table_action = menu.addAction("Afficher dans le tableau")
        table_action.triggered.connect(
            lambda _checked=False, path=relative_path: self.showInTableRequested.emit(path)
        )
        timeline_action = menu.addAction("Localiser dans la frise temporelle")
        if self._photo_has_original_date(index, model):
            timeline_action.triggered.connect(
                lambda _checked=False, path=relative_path: self.showInTimelineRequested.emit(
                    path
                )
            )
        else:
            timeline_action.setEnabled(False)
            timeline_action.setToolTip("Photographie sans date : absente de la frise temporelle")
        gps_action = menu.addAction("Localiser dans la carte GPS")
        if self._photo_has_valid_gps(index, model):
            gps_action.triggered.connect(
                lambda _checked=False, path=relative_path: self.showInGpsMapRequested.emit(
                    path
                )
            )
        else:
            gps_action.setEnabled(False)
            gps_action.setToolTip(
                "Photographie sans coordonnées GPS exploitables : absente de la carte GPS"
            )
        try:
            menu.exec(self.viewport().mapToGlobal(pos))
        finally:
            menu.deleteLater()


class PhotoTableView(QTableView):
    """Tableau des photographies avec menu contextuel aligné sur les autres vues.

    La sélection multiple est native (``ExtendedSelection`` + ``SelectRows``).
    Le clic droit préserve la sélection si la ligne cliquée en fait partie,
    sinon il la remplace par cette ligne. En sélection unique, le menu propose
    les actions d'état puis la navigation vers les autres vues ; en sélection
    multiple, seules les actions de lot sont affichées.
    """

    selectionChanged = Signal(list)
    rejectionRequested = Signal(list, bool)
    showInGalleryRequested = Signal(str)
    showInTimelineRequested = Signal(str)
    showInGpsMapRequested = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._source_path: Path | None = None
        self._path_overrides: dict[str, str] = {}
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)

    def setModel(self, model) -> None:
        super().setModel(model)
        selection = self.selectionModel()
        if selection is not None:
            selection.selectionChanged.connect(self._on_selection_changed)

    def _on_selection_changed(self, *_args) -> None:
        self.selectionChanged.emit(self.selected_paths())

    def selected_paths(self) -> list[str]:
        selection = self.selectionModel()
        if selection is None or self.model() is None:
            return []
        paths: list[str] = []
        for index in selection.selectedRows():
            path = PhotoGalleryView._path_of_index(index)
            if path:
                paths.append(path)
        return paths

    def set_source_path(self, path) -> None:
        """Racine du dataset (fournie par le rapport en fin d'analyse)."""
        self._source_path = Path(path) if path is not None else None
        self._path_overrides = {}

    def set_path_overrides(self, overrides: Mapping[str, str]) -> None:
        """Après préparation : clé d'analyse → emplacement disque courant."""
        safe: dict[str, str] = {}
        for key, target in overrides.items():
            if not PhotoGalleryView._is_safe_relative(target):
                raise ValueError(f"Chemin de photographie hors dataset interdit : {target!r}")
            safe[key] = target
        self._path_overrides = safe

    def _resolved_photo_candidate(self, relative_path: str) -> Path | None:
        if self._source_path is None or not relative_path:
            return None
        current = self._path_overrides.get(relative_path, relative_path)
        if not PhotoGalleryView._is_safe_relative(current):
            return None
        return self._source_path / current

    def _resolved_photo_path(self, relative_path: str) -> Path | None:
        candidate = self._resolved_photo_candidate(relative_path)
        if candidate is None:
            return None
        try:
            if not candidate.is_file():
                return None
        except OSError:
            return None
        return candidate

    def _resolved_photo_folder(self, relative_path: str) -> Path | None:
        candidate = self._resolved_photo_candidate(relative_path)
        if candidate is None:
            return None
        folder = candidate.parent
        try:
            if not folder.is_dir():
                return None
        except OSError:
            return None
        return folder

    def _open_photo(self, path: Path) -> None:
        """Ouvre la photographie dans l'application associée par le système."""
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            QMessageBox.warning(
                self,
                "Ouvrir la photographie",
                f"Impossible d'ouvrir la photographie :\n{path}",
            )

    def _open_destination_folder(self, folder: Path) -> None:
        """Ouvre le dossier contenant la photo dans l'explorateur système."""
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
            QMessageBox.warning(
                self,
                "Ouvrir le dossier de destination",
                f"Impossible d'ouvrir le dossier :\n{folder}",
            )

    def _show_context_menu(self, pos: QPoint) -> None:
        index = self.indexAt(pos)
        if not index.isValid():
            return
        model = self.model()
        if model is None:
            return
        selection = self.selectionModel()
        selected_rows: set[int] = set()
        if selection is not None:
            selected_rows = {idx.row() for idx in selection.selectedRows()}
            # Passer par la colonne « Fichier » (toujours activée) évite
            # l'échec de sélection d'une ligne UNUSABLE depuis « Rejeter ».
            file_column = _model_column_index(model, "file")
            anchor = (
                index.sibling(index.row(), file_column)
                if file_column is not None else index
            )
            if index.row() not in selected_rows:
                selection.select(
                    anchor,
                    QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows,
                )
            selection.setCurrentIndex(anchor, QItemSelectionModel.NoUpdate)
        selected_pairs: list[tuple[str, str]] = []
        if selection is not None:
            for row_index in sorted(
                selection.selectedRows(), key=lambda idx: idx.row()
            ):
                path = PhotoGalleryView._path_of_index(row_index)
                if path:
                    selected_pairs.append(
                        (path, PhotoGalleryView._status_code_for_index(row_index, model))
                    )
        if not selected_pairs:
            return
        mutable_pairs = [
            (path, status)
            for path, status in selected_pairs
            if status != PhotoStatus.UNUSABLE.value
        ]
        mutable_paths = [path for path, _status in mutable_pairs]
        has_rejected = any(
            status == PhotoStatus.REJECTED.value for _path, status in mutable_pairs
        )
        has_not_rejected = any(
            status != PhotoStatus.REJECTED.value for _path, status in mutable_pairs
        )
        lock_reason = model_lock_reason(model)
        menu = QMenu(self)
        try:
            menu.setStyleSheet(CONTEXT_MENU_QSS)
            if not mutable_paths:
                locked_action = menu.addAction("Non exploitable — état verrouillé")
                locked_action.setEnabled(False)
            else:
                if has_not_rejected:
                    if lock_reason is not None:
                        frozen_action = menu.addAction(lock_reason_menu_label(lock_reason))
                        frozen_action.setEnabled(False)
                        frozen_action.setToolTip(lock_reason_tooltip(lock_reason))
                    else:
                        reject_action = menu.addAction(
                            f"Rejeter la sélection ({len(mutable_paths)})"
                        )
                        reject_action.triggered.connect(
                            lambda _checked=False, paths=list(mutable_paths): (
                                self.rejectionRequested.emit(paths, True)
                            )
                        )
                if has_rejected:
                    keep_action = menu.addAction(
                        f"Conserver la sélection ({len(mutable_paths)})"
                    )
                    if lock_reason not in (None, LOCK_REASON_DUPLICATES):
                        keep_action.setEnabled(False)
                        keep_action.setToolTip(lock_reason_tooltip(lock_reason))
                    else:
                        keep_action.triggered.connect(
                            lambda _checked=False, paths=list(mutable_paths): (
                                self.rejectionRequested.emit(paths, False)
                            )
                        )
            if len(selected_pairs) == 1:
                relative_path, _status = selected_pairs[0]
                menu.addSeparator()
                open_path = self._resolved_photo_path(relative_path)
                open_action = menu.addAction("Ouvrir la photographie")
                if open_path is None:
                    open_action.setEnabled(False)
                    open_action.setToolTip("Fichier introuvable ou chemin invalide")
                else:
                    open_action.triggered.connect(
                        lambda _checked=False, photo_path=open_path: self._open_photo(
                            photo_path
                        )
                    )
                folder_path = self._resolved_photo_folder(relative_path)
                folder_action = menu.addAction("Ouvrir le dossier de destination")
                if folder_path is None:
                    folder_action.setEnabled(False)
                    folder_action.setToolTip("Dossier introuvable ou chemin invalide")
                else:
                    folder_action.triggered.connect(
                        lambda _checked=False, folder=folder_path: (
                            self._open_destination_folder(folder)
                        )
                    )
                menu.addSeparator()
                gallery_action = menu.addAction("Afficher dans la galerie")
                gallery_action.triggered.connect(
                    lambda _checked=False, path=relative_path: (
                        self.showInGalleryRequested.emit(path)
                    )
                )
                timeline_action = menu.addAction("Localiser dans la frise temporelle")
                if PhotoGalleryView._photo_has_original_date(index, model):
                    timeline_action.triggered.connect(
                        lambda _checked=False, path=relative_path: (
                            self.showInTimelineRequested.emit(path)
                        )
                    )
                else:
                    timeline_action.setEnabled(False)
                    timeline_action.setToolTip(
                        "Photographie sans date : absente de la frise temporelle"
                    )
                gps_action = menu.addAction("Localiser dans la carte GPS")
                if PhotoGalleryView._photo_has_valid_gps(index, model):
                    gps_action.triggered.connect(
                        lambda _checked=False, path=relative_path: (
                            self.showInGpsMapRequested.emit(path)
                        )
                    )
                else:
                    gps_action.setEnabled(False)
                    gps_action.setToolTip(
                        "Photographie sans coordonnées GPS exploitables : "
                        "absente de la carte GPS"
                    )
            menu.exec(self.viewport().mapToGlobal(pos))
        finally:
            menu.deleteLater()