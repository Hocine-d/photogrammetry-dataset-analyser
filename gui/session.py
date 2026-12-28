"""État partagé de la fenêtre principale (thread principal uniquement)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from core.decisions import DecisionStore
from core.duplicates import EMPTY_DUPLICATE_PLAN, DuplicatePlan
from core.models import DatasetReport, PhotoRecord
from readers.exiftool_client import ExifToolClient


@dataclass
class Session:
    """État partagé du parcours GUI.

    Vit exclusivement sur le thread principal : ne traverse jamais la frontière
    de thread vers un worker (qui ne reçoit que des snapshots / vues gelées).
    """

    config: dict[str, Any]
    exiftool_client: ExifToolClient
    report: DatasetReport | None = None
    store: DecisionStore | None = None
    photos_by_path: dict[str, PhotoRecord] = field(default_factory=dict)
    analysis_stale: bool = False
    duplicates: DuplicatePlan = EMPTY_DUPLICATE_PLAN