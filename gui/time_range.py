"""Façade de compatibilité de ``core.time_range`` (module pur sans Qt).

L'implémentation canonique vit dans ``core/time_range.py`` afin d'être
partagée entre l'interface (tableau de bord, Profil dataset) et les services
(rapport HTML exporté) sans import de ``gui.*`` côté services.
"""

from __future__ import annotations

from core.time_range import (
    MAX_PROFILE_SESSIONS,
    SESSION_GAP_FACTOR,
    SESSION_MEDIAN_MIN_DELTAS,
    SESSION_MIN_GAP_SECONDS,
    SessionSplit,
    TimeSession,
    format_time_range,
    format_time_range_text,
    format_time_sessions,
    format_time_sessions_prose,
    format_time_sessions_prose_sections,
    refine_with_subsec,
    split_time_sessions,
)

__all__ = [
    "MAX_PROFILE_SESSIONS",
    "SESSION_GAP_FACTOR",
    "SESSION_MEDIAN_MIN_DELTAS",
    "SESSION_MIN_GAP_SECONDS",
    "SessionSplit",
    "TimeSession",
    "format_time_range",
    "format_time_range_text",
    "format_time_sessions",
    "format_time_sessions_prose",
    "format_time_sessions_prose_sections",
    "refine_with_subsec",
    "split_time_sessions",
]
