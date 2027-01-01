"""Modèles de données immuables de l'application (analyse, préparation et édition EXIF).

Toutes les dataclasses échangées entre le moteur, les services et l'interface
(via les signaux Qt) sont gelées : ``frozen=True``, ``slots=True``, collections
converties en tuples et mappings gelés en profondeur en ``MappingProxyType``.
"""

from __future__ import annotations

import re
import threading
import weakref
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Any, TypeVar

from core.immutable import deep_freeze
from core.read_mode import ReadCheckDecision

_EnumT = TypeVar("_EnumT", bound=Enum)


class ReadResult(str, Enum):
    """Résultat du contrôle de lecture d'une photographie."""

    OK = "ok"
    METADATA_ONLY = "metadata_only"
    UNREADABLE = "unreadable"
    UNSUPPORTED = "unsupported"


class PhotoStatus(str, Enum):
    """Statut de décision d'une photographie."""

    TO_REVIEW = "to_review"
    KEPT = "kept"
    REJECTED = "rejected"
    UNUSABLE = "unusable"


class Severity(str, Enum):
    """Niveau d'un signalement. La clé JSON « problematique » est sans accent."""

    INFORMATION = "information"
    ATTENTION = "attention"
    AVERTISSEMENT = "avertissement"
    PROBLEMATIQUE = "problematique"


#: Niveaux de sévérité ordonnés du plus grave au plus faible.
SEVERITY_ORDER: tuple[str, ...] = (
    Severity.PROBLEMATIQUE.value,
    Severity.AVERTISSEMENT.value,
    Severity.ATTENTION.value,
    Severity.INFORMATION.value,
)


class Scope(str, Enum):
    """Portée d'un signalement."""

    PHOTO = "photo"
    DATASET = "dataset"


class Orientation(str, Enum):
    """Orientation géométrique effective."""

    LANDSCAPE = "landscape"
    PORTRAIT = "portrait"
    SQUARE_OR_OTHER = "square_or_other"


class GpsState(str, Enum):
    """État des données GPS d'une photographie."""

    ABSENT = "absent"
    OK = "ok"
    INCOMPLETE = "incomplete"


#: Libellés français des orientations pour l'interface et les rapports.
ORIENTATION_LABELS: Mapping[str, str] = MappingProxyType(
    {
        Orientation.LANDSCAPE.value: "Paysage",
        Orientation.PORTRAIT.value: "Portrait",
        Orientation.SQUARE_OR_OTHER.value: "Carré ou autre",
    }
)

#: Libellés français des statuts.
PHOTO_STATUS_LABELS: Mapping[str, str] = MappingProxyType(
    {
        PhotoStatus.TO_REVIEW.value: "À examiner",
        PhotoStatus.KEPT.value: "Conservée",
        PhotoStatus.REJECTED.value: "Rejetée",
        PhotoStatus.UNUSABLE.value: "Non exploitable",
    }
)

#: Regroupement d'affichage des statuts : ``to_review`` et ``kept`` sont
#: présentés comme un seul groupe « Conservée » dans toute l'interface et
#: les rapports ; ``rejected`` et ``unusable`` restent distincts.
STATUS_GROUP_OF_CODE: Mapping[str, str] = MappingProxyType(
    {
        PhotoStatus.KEPT.value: "conserved",
        PhotoStatus.TO_REVIEW.value: "conserved",
        PhotoStatus.REJECTED.value: "rejected",
        PhotoStatus.UNUSABLE.value: "unusable",
    }
)
STATUS_GROUP_LABELS: Mapping[str, str] = MappingProxyType(
    {
        "conserved": "Conservée",
        "rejected": "Rejetée",
        "unusable": "Non exploitable",
    }
)

#: Libellés français des niveaux de sévérité.
SEVERITY_LABELS: Mapping[str, str] = MappingProxyType(
    {
        Severity.INFORMATION.value: "Information",
        Severity.ATTENTION.value: "Attention",
        Severity.AVERTISSEMENT.value: "Avertissement",
        Severity.PROBLEMATIQUE.value: "Problématique",
    }
)


# ---------------------------------------------------------------------------
# Aides internes de validation, normalisation et indexation O(1).
# ---------------------------------------------------------------------------

_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")

_CACHE_LOCK = threading.RLock()
_AFFECTED_SET_CACHE: dict[int, tuple[weakref.ref[object], frozenset[str]]] = {}
_FINDINGS_INDEX_CACHE: dict[
    int, tuple[weakref.ref[object], Mapping[str, tuple[Finding, ...]]]
] = {}


class _WeakRefSlot:
    """Fournit uniquement le slot ``__weakref__`` sans ajouter de champ dataclass."""

    __slots__ = ("__weakref__",)


def _cache_get_or_build(
    cache: dict[int, tuple[weakref.ref[object], Any]],
    obj: object,
    builder: Callable[[], Any],
) -> Any:
    key = id(obj)
    with _CACHE_LOCK:
        entry = cache.get(key)
        if entry is not None and entry[0]() is obj:
            return entry[1]
    value = builder()

    def _evict(
        dead_ref: weakref.ref[object],
        _cache: dict[int, tuple[weakref.ref[object], Any]] = cache,
        _key: int = key,
    ) -> None:
        with _CACHE_LOCK:
            existing = _cache.get(_key)
            if existing is not None and existing[0] is dead_ref:
                del _cache[_key]

    ref = weakref.ref(obj, _evict)
    with _CACHE_LOCK:
        entry = cache.get(key)
        if entry is not None and entry[0]() is obj:
            return entry[1]
        cache[key] = (ref, value)
        return value


def _coerce_str_tuple(value: Any, *, field_name: str) -> tuple[str, ...]:
    """Convertit ``None -> ()``, ``str -> (str,)`` et itérable -> ``tuple[str, ...]``."""
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (bytes, bytearray)):
        raise TypeError(f"{field_name} attend des chaînes str, pas {type(value).__name__}.")
    items = tuple(value)
    for item in items:
        if not isinstance(item, str):
            raise TypeError(
                f"{field_name} ne doit contenir que des str (reçu {type(item).__name__})."
            )
    return items


def _freeze_mapping(value: Any, *, field_name: str) -> Mapping[str, Any]:
    """Valide que ``value`` est un ``Mapping`` et le gèle en profondeur."""
    if not isinstance(value, Mapping):
        raise TypeError(
            f"{field_name} doit être un Mapping (reçu {type(value).__name__})."
        )
    frozen = deep_freeze(value)
    if isinstance(frozen, MappingProxyType):
        return frozen
    return MappingProxyType(dict(frozen))


def _coerce_enum(value: Any, enum_cls: type[_EnumT], *, field_name: str) -> _EnumT:
    """Garantit une instance de ``enum_cls`` (accepte sa valeur ``str``)."""
    if isinstance(value, enum_cls):
        return value
    if isinstance(value, str):
        return enum_cls(value)
    raise TypeError(
        f"{field_name} doit être une instance de {enum_cls.__name__} "
        f"(reçu {type(value).__name__})."
    )


def is_naive_datetime(dt: datetime) -> bool:
    """Vrai si ``dt`` est naïf selon Python (``tzinfo is None`` ou ``utcoffset() is None``).

    Prédicat unique partagé par le moteur, ``core/time_range.py``, la Carte GPS,
    le rapport HTML et la Frise temporelle pour partitionner les dates sans
    fuseau et avec fuseau.
    """
    return dt.tzinfo is None or dt.utcoffset() is None


def _validate_archived_dirs(raw: Any) -> tuple[str, ...]:
    """Valide que ``archived_dirs`` ne contient que des noms simples relatifs à ``<source>/``."""
    if isinstance(raw, (bytes, bytearray)):
        raise TypeError("archived_dirs attend des noms de dossiers str, pas bytes.")
    archived = (raw,) if isinstance(raw, str) else tuple(raw)
    for name in archived:
        if not isinstance(name, str):
            raise ValueError(
                "archived_dirs ne doit contenir que des noms simples "
                f"relatifs à <source>/ : {name!r}"
            )
        if (
            not name
            or not name.strip()
            or "/" in name
            or "\\" in name
            or "\x00" in name
            or any(ord(ch) < 32 for ch in name)
            or name in (".", "..")
            or name.endswith((" ", "."))
            or _WINDOWS_DRIVE_RE.match(name)
            or name.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES
        ):
            raise ValueError(
                "archived_dirs ne doit contenir que des noms simples "
                f"relatifs à <source>/ : {name!r}"
            )
    return archived


def camera_display_label(make: str | None, model: str | None) -> str | None:
    """Libellé « Make Model » sans répétition de la marque.

    Beaucoup de boîtiers écrivent la marque dans Model (« Canon EOS 550D »),
    d'autres non (« EOS 550D »). Concaténer aveuglément produit
    « Canon Canon EOS 550D » et sépare un même appareil en deux groupes.
    Si les deux champs sont renseignés, on ne préfixe par Make que si Model
    n'est pas égal à Make et ne commence pas déjà par Make suivi d'un espace ;
    si un seul champ est renseigné, il est retourné tel quel (ou ``None`` si
    aucun). Comparaison insensible à la casse, espaces réduits ; la casse
    d'origine est conservée pour l'affichage. Fonction pure : aucune valeur
    n'est inventée et les champs bruts ne sont pas modifiés.
    """
    cleaned = [" ".join(p.split()) for p in (make, model) if p and p.strip()]
    if not cleaned:
        return None
    if len(cleaned) == 1:
        return cleaned[0]
    make_clean, model_clean = cleaned
    lowered, brand = model_clean.casefold(), make_clean.casefold()
    if lowered == brand or lowered.startswith(brand + " "):
        return model_clean
    return f"{make_clean} {model_clean}"


@dataclass(frozen=True, slots=True)
class GpsData:
    """Coordonnées GPS exploitables.

    Convention attendue : WGS84 décimal, négatif au sud et à l'ouest
    (non validée à l'instanciation).
    """

    latitude: float
    longitude: float
    altitude_m: float | None = None


@dataclass(frozen=True, slots=True)
class PhotoRecord:
    """Enregistrement d'une photographie analysée.

    ``relative_path`` est la seule clé d'identification. Par contrat avec les
    lecteurs, une valeur EXIF manquante vaut ``None``, jamais ``0`` ni ``""``
    (non vérifié à l'instanciation). Les signalements appartiennent au
    :class:`DatasetReport`, les décisions au ``DecisionStore``.
    """

    relative_path: str
    filename: str
    extension: str
    size_bytes: int
    mtime: float
    mtime_ns: int
    format: str | None
    width_raw: int | None
    height_raw: int | None
    width_effective: int | None
    height_effective: int | None
    orientation: Orientation | None
    read_result: ReadResult
    read_error: str | None
    integrity_fingerprint: str | None = None
    quick_hash: str | None = None
    sha256_full: str | None = None
    camera_make: str | None = None
    camera_model: str | None = None
    lens_model: str | None = None
    focal_length_mm: float | None = None
    focal_length_35mm: float | None = None
    aperture_f: float | None = None
    iso: int | None = None
    exposure_time_s: float | None = None
    datetime_original: datetime | None = None
    subsec: str | None = None
    orientation_tag: int | None = None
    white_balance: str | None = None
    flash_fired: bool | None = None
    gps: GpsData | None = None
    gps_state: GpsState = GpsState.ABSENT
    exif_warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.orientation is not None:
            object.__setattr__(
                self,
                "orientation",
                _coerce_enum(self.orientation, Orientation, field_name="orientation"),
            )
        object.__setattr__(
            self,
            "read_result",
            _coerce_enum(self.read_result, ReadResult, field_name="read_result"),
        )
        object.__setattr__(
            self,
            "gps_state",
            _coerce_enum(self.gps_state, GpsState, field_name="gps_state"),
        )
        object.__setattr__(
            self,
            "exif_warnings",
            _coerce_str_tuple(self.exif_warnings, field_name="exif_warnings"),
        )

    @property
    def has_gps(self) -> bool:
        """Vrai si les coordonnées GPS sont exploitables."""
        return self.gps_state == GpsState.OK and self.gps is not None

    @property
    def camera_label(self) -> str | None:
        """Libellé « Make Model » sans répétition de la marque (cf. camera_display_label)."""
        return camera_display_label(self.camera_make, self.camera_model)


@dataclass(frozen=True, slots=True)
class Finding(_WeakRefSlot):
    """Signalement produit par une règle."""

    rule_id: str
    severity: Severity
    scope: Scope
    message: str
    details: Mapping[str, Any] = field(default_factory=dict)
    affected_files: tuple[str, ...] = ()
    recommendation: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "severity", _coerce_enum(self.severity, Severity, field_name="severity")
        )
        object.__setattr__(
            self, "scope", _coerce_enum(self.scope, Scope, field_name="scope")
        )
        object.__setattr__(
            self, "details", _freeze_mapping(self.details, field_name="details")
        )
        object.__setattr__(
            self,
            "affected_files",
            _coerce_str_tuple(self.affected_files, field_name="affected_files"),
        )

    def affects(self, relative_path: str) -> bool:
        affected_set: frozenset[str] = _cache_get_or_build(
            _AFFECTED_SET_CACHE,
            self,
            lambda: frozenset(self.affected_files),
        )
        return relative_path in affected_set


@dataclass(frozen=True, slots=True)
class ScanSummary:
    """Synthèse de l'inventaire."""

    total_files_detected: int
    images_supported: int
    non_image_files_ignored: int
    unreadable_files: int
    total_volume_bytes: int


@dataclass(frozen=True, slots=True)
class DatedEntry:
    """Photographie datée appartenant à une cohorte temporelle.

    Par contrat avec le moteur d'analyse, ``datetime_original`` conserve la date
    telle qu'enregistrée (naïve ou offset-aware) et ``refined`` intègre les
    sous-secondes de ``SubSecTimeOriginal`` sous forme de microsecondes (sinon
    identique à ``datetime_original``, avec résolution à la seconde et Δt = 0 s
    possible).
    """

    relative_path: str
    datetime_original: datetime
    refined: datetime
    subsec: str | None


#: Bases temporelles reconnues : cohorte offset-aware ou naïve.
TEMPORAL_BASES: tuple[str, ...] = ("offset-aware", "naive")


@dataclass(frozen=True, slots=True)
class TemporalCohort:
    """Cohorte temporelle comparable : ``"offset-aware"`` ou ``"naive"``.

    ``__post_init__`` valide ``base`` (``TEMPORAL_BASES``) et refuse de mêler
    des dates ``refined`` naïves et offset-aware (critère ``tzinfo is None``
    ou ``utcoffset() is None``) ; il ne vérifie pas la cohérence entre ``base``
    et ce statut, ni ``datetime_original``.
    ``entries`` est triée selon ``refined`` (instant UTC si offset-aware, heure
    murale si naïve), égalité départagée par ``relative_path``. ``deltas_s[i]``
    est l'écart en secondes entre ``entries[i].refined`` et
    ``entries[i+1].refined``, recalculé sur les entrées triées (vide si moins
    de deux entrées).
    """

    base: str
    entries: tuple[DatedEntry, ...] = ()
    deltas_s: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        if self.base not in TEMPORAL_BASES:
            raise ValueError(
                f"Base temporelle inconnue : {self.base!r} (attendu : {', '.join(TEMPORAL_BASES)})."
            )
        entries = tuple(self.entries)
        if entries:
            first_naive = is_naive_datetime(entries[0].refined)
            if any(is_naive_datetime(entry.refined) != first_naive for entry in entries[1:]):
                raise ValueError(
                    "Une cohorte temporelle ne peut pas mêler dates naïves et offset-aware."
                )
        sorted_entries = tuple(
            sorted(entries, key=lambda e: (e.refined, e.relative_path))
        )
        object.__setattr__(self, "entries", sorted_entries)
        # deltas_s est toujours recalculé sur les entrées triées ; la valeur
        # éventuellement fournie au constructeur est ignorée.
        object.__setattr__(
            self,
            "deltas_s",
            tuple(
                (sorted_entries[i + 1].refined - sorted_entries[i].refined).total_seconds()
                for i in range(len(sorted_entries) - 1)
            ),
        )

    @property
    def count(self) -> int:
        return len(self.entries)

    @property
    def base_label(self) -> str:
        """Libellé français de la base temporelle."""
        if self.base == "offset-aware":
            return "dates avec décalage horaire explicite"
        return "dates locales sans décalage"


@dataclass(frozen=True, slots=True)
class ExifToolRunStatus:
    """État du sous-système ExifTool pendant l'analyse."""

    available: bool
    failed_batches: int = 0
    cause: str | None = None
    affected_files: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "affected_files",
            _coerce_str_tuple(self.affected_files, field_name="affected_files"),
        )


@dataclass(frozen=True, slots=True)
class AnalysisStats:
    """Agrégats précalculés par le moteur d'analyse.

    Les règles ne recalculent jamais ces valeurs ; elles les lisent.
    """

    exposure_time_median_s: float | None
    exposure_time_sample_count: int
    cohorts: tuple[TemporalCohort, ...] = ()
    dates_missing_count: int = 0
    dates_unparseable_count: int = 0
    exiftool: ExifToolRunStatus = field(default_factory=lambda: ExifToolRunStatus(available=False))
    ignored_files: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "cohorts", tuple(self.cohorts))
        object.__setattr__(
            self,
            "ignored_files",
            _coerce_str_tuple(self.ignored_files, field_name="ignored_files"),
        )

    @property
    def photos_without_valid_date(self) -> int:
        """Nombre de photographies sans date exploitable (absente ou non interprétable)."""
        return self.dates_missing_count + self.dates_unparseable_count


@dataclass(frozen=True, slots=True)
class RuleContext:
    """Contexte d'évaluation d'une règle."""

    config: Mapping[str, Any]
    photos: tuple[PhotoRecord, ...]
    stats: AnalysisStats
    findings: tuple[Finding, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "config", _freeze_mapping(self.config, field_name="config")
        )
        object.__setattr__(
            self, "photos", tuple(sorted(self.photos, key=lambda p: p.relative_path))
        )
        object.__setattr__(self, "findings", tuple(self.findings))

    def with_findings(self, findings: Iterable[Finding]) -> RuleContext:
        """Retourne un nouveau contexte sans re-trier ni re-geler ``config`` et ``photos``."""
        clone = object.__new__(RuleContext)
        object.__setattr__(clone, "config", self.config)
        object.__setattr__(clone, "photos", self.photos)
        object.__setattr__(clone, "stats", self.stats)
        object.__setattr__(clone, "findings", tuple(findings))
        return clone


def _affected_files(finding: Finding) -> frozenset[str]:
    return frozenset(finding.affected_files)


def _build_findings_index(report: DatasetReport) -> Mapping[str, tuple[Finding, ...]]:
    index: dict[str, list[Finding]] = {}
    for finding in report.findings:
        affected_set: frozenset[str] = _cache_get_or_build(
            _AFFECTED_SET_CACHE,
            finding,
            partial(_affected_files, finding),
        )
        for path in affected_set:
            index.setdefault(path, []).append(finding)
    return MappingProxyType({path: tuple(items) for path, items in index.items()})


@dataclass(frozen=True, slots=True)
class DatasetReport(_WeakRefSlot):
    """Résultat d'une analyse (complet, ou partiel si ``is_partial`` vaut ``True``)."""

    source_path: Path
    default_dataset_name: str
    generated_at: datetime
    app_version: str
    analysis_config: Mapping[str, Any]
    summary: ScanSummary
    photos: tuple[PhotoRecord, ...]
    findings: tuple[Finding, ...]
    ignored_files: tuple[str, ...] = ()
    is_partial: bool = False
    read_check: ReadCheckDecision | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "analysis_config",
            _freeze_mapping(self.analysis_config, field_name="analysis_config"),
        )
        object.__setattr__(
            self, "photos", tuple(sorted(self.photos, key=lambda p: p.relative_path))
        )
        object.__setattr__(self, "findings", tuple(self.findings))
        object.__setattr__(
            self,
            "ignored_files",
            _coerce_str_tuple(self.ignored_files, field_name="ignored_files"),
        )

    def findings_for(self, relative_path: str) -> tuple[Finding, ...]:
        """Signalements qui concernent une photographie donnée."""
        index: Mapping[str, tuple[Finding, ...]] = _cache_get_or_build(
            _FINDINGS_INDEX_CACHE,
            self,
            lambda: _build_findings_index(self),
        )
        return index.get(relative_path, ())

    def warm_caches(self) -> None:
        """Pré-remplit les caches internes (index des constats) hors thread UI.

        Thread-safe et idempotente : ne mute pas l'objet gelé et ne fait que
        garantir la présence de l'index dans ``_FINDINGS_INDEX_CACHE``.
        """
        _cache_get_or_build(
            _FINDINGS_INDEX_CACHE,
            self,
            lambda: _build_findings_index(self),
        )

    def counts_by_severity(self) -> dict[str, int]:
        """Compteurs de signalements par niveau.

        Dict mutable contenant toutes les clés de ``SEVERITY_ORDER``.
        """
        counts = {level: 0 for level in SEVERITY_ORDER}
        for finding in self.findings:
            counts[finding.severity.value] += 1
        return counts


@dataclass(frozen=True, slots=True)
class PreparationOperation:
    """Une opération de préparation, alignée sur les colonnes du CSV."""

    timestamp: str
    status: str
    source_relative_path: str
    source_name: str
    source_size_bytes: int
    source_mtime_ns: int
    source_integrity_fingerprint: str | None
    source_quick_hash: str | None
    source_sha256_full: str | None
    destination_relative_path: str | None
    destination_name: str | None
    operation_result: str
    operation_error: str


#: Résultats ``skipped_*`` considérés comme une anomalie à examiner.
#: ``skipped_already_done`` est bénin et volontairement exclu ; les résultats
#: ``failed_*`` et toute issue hors ``BENIGN_PREPARATION_RESULTS`` sont détectés
#: dans ``anomaly_operations()``.
ANOMALY_RESULTS: tuple[str, ...] = (
    "skipped_collision",
    "skipped_source_missing",
    "skipped_source_changed",
    "skipped_destination_mismatch",
    "skipped_integrity_unavailable",
)

#: Seules issues de préparation considérées comme bénignes.
BENIGN_PREPARATION_RESULTS: frozenset[str] = frozenset(
    {"renamed", "moved", "skipped_already_done"}
)


def is_operation_usable_for_metashape(status: str, operation_result: str) -> bool:
    """Vrai si la dernière issue d'une source la rend exploitable par Metashape."""
    return status == "Accepted" and operation_result in (
        "renamed",
        "skipped_already_done",
    )


def has_usable_metashape_operations(
    rows: Iterable[tuple[str, str, str]],
) -> bool:
    """Évalue un flux ``(source_relative_path, status, operation_result)`` en ajout seul.

    Seule la dernière opération par ``source_relative_path`` compte (repli sur
    l'index si ``source_relative_path`` est vide).
    """
    latest: dict[str | int, tuple[str, str]] = {}
    for index, (source_relative_path, status, operation_result) in enumerate(rows):
        latest[source_relative_path or index] = (status, operation_result)
    return any(
        is_operation_usable_for_metashape(status, result)
        for status, result in latest.values()
    )


@dataclass(frozen=True, slots=True)
class PreparationSummary:
    """Résultat de la préparation.

    ``is_cancelled`` indique une exécution interrompue par l'utilisateur : le
    résumé est alors partiel et ne peut jamais être considéré comme réussi.
    """

    prepared_at: datetime
    is_resume: bool
    archived_dirs: tuple[str, ...]
    source_path: Path
    prep_dir: Path
    accepted_count: int
    rejected_count: int
    unreadable_count: int
    renamed_count: int
    moved_count: int
    failed_count: int
    skipped_count: int
    operations: tuple[PreparationOperation, ...] = ()
    is_cancelled: bool = False

    def __post_init__(self) -> None:
        archived = _validate_archived_dirs(self.archived_dirs)
        if self.is_resume and archived:
            raise ValueError(
                "Inviolable : une reprise n'archive jamais (is_resume ⇒ archived_dirs vide)."
            )
        object.__setattr__(self, "archived_dirs", archived)
        object.__setattr__(self, "operations", tuple(self.operations))

    def anomaly_operations(self) -> tuple[PreparationOperation, ...]:
        """Opérations en échec, anormales ou au résultat inconnu (hors issues bénignes)."""
        return tuple(
            op
            for op in self.operations
            if op.operation_result.startswith("failed_")
            or op.operation_result in ANOMALY_RESULTS
            or op.operation_result not in BENIGN_PREPARATION_RESULTS
        )

    def is_successful(self) -> bool:
        """Critère de réussite : exécution menée à son terme (non annulée),
        aucun échec, aucune anomalie."""
        return (
            not self.is_cancelled
            and self.failed_count == 0
            and not self.anomaly_operations()
        )

    def is_usable_for_metashape(self) -> bool:
        """Préparation « exploitable ».

        Le journal est en ajout seul : une même source peut y figurer plusieurs
        fois (par exemple ``renamed`` puis ``skipped_destination_mismatch`` après
        une reprise). Seule sa dernière opération compte (repli sur l'index si
        ``source_relative_path`` est vide).
        """
        return has_usable_metashape_operations(
            (op.source_relative_path, op.status, op.operation_result)
            for op in self.operations
        )


@dataclass(frozen=True, slots=True)
class PreparationPrecheck:
    """Résultat de la vérification préalable à la préparation.

    Par contrat avec le service de préparation, ``rejected_exists`` signale
    que le dossier ``_Rejected/`` contient au moins un élément effectif
    (fichier ou lien symbolique ; un ``_Rejected/`` vide ou ne contenant que des
    sous-dossiers vides après un archivage ou un nettoyage manuel n'est pas
    considéré comme un artefact de préparation).
    """

    can_proceed: bool
    rejected_exists: bool
    prep_dir_exists: bool
    rename_mapping_readable: bool
    plan_readable: bool
    message: str

    @property
    def resume_possible(self) -> bool:
        return self.rename_mapping_readable and self.plan_readable

    @property
    def artifact_exists(self) -> bool:
        """Vrai si au moins un artefact de préparation existe ou si ``can_proceed`` est faux.

        ``prep_dir_exists`` n'est pas pris en compte seul (``_prep/`` peut
        exister pour d'autres fichiers). ``can_proceed`` faux signale un blocage
        même si le plan et le journal sont illisibles (ni « reprise » ni
        « lisible »). Aucun couplage n'est imposé entre les champs :
        ``artifact_exists`` peut valoir ``True`` alors que ``can_proceed``
        vaut ``True``.
        """
        return (
            self.rejected_exists
            or self.rename_mapping_readable
            or self.plan_readable
            or not self.can_proceed
        )


@dataclass(frozen=True, slots=True)
class ExifEditSummary:
    """Résumé d'une opération EXIF, y compris son achèvement global."""

    operation: str
    processed_count: int
    skipped_no_gps_count: int
    skipped_unsupported_count: int
    failed_count: int
    export_file: Path | None
    mapping_file: Path
    global_error: str = ""
    unprocessed_files: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "unprocessed_files",
            _coerce_str_tuple(self.unprocessed_files, field_name="unprocessed_files"),
        )