"""Façade de compatibilité de ``core.time_range`` (module pur sans Qt).

L'implémentation canonique vit dans ``core/time_range.py`` afin d'être
partagée entre l'interface (tableau de bord, Profil dataset) et les services
(rapport HTML exporté) sans import de ``gui.*`` côté services.
"""

from __future__ import annotations

from core.time_range import (
    AWARE_BASE,
    MAX_PROFILE_SESSIONS,
    NAIVE_BASE,
    SESSION_GAP_FACTOR,
    SESSION_MEDIAN_MIN_DELTAS,
    SESSION_MIN_GAP_SECONDS,
    SessionSplit,
    TimeSession,
    adaptive_gap_threshold_from_deltas,
    adaptive_session_gaps_by_base,
    default_session_gap_seconds,
    format_temporal_axis,
    format_time_range,
    format_time_range_text,
    format_time_sessions,
    format_time_sessions_prose,
    format_time_sessions_prose_sections,
    preferred_time_base,
    refine_with_subsec,
    split_time_sessions,
    temporal_axis_seconds,
    temporal_base,
)

__all__ = [
    "AWARE_BASE",
    "MAX_PROFILE_SESSIONS",
    "NAIVE_BASE",
    "SESSION_GAP_FACTOR",
    "SESSION_MEDIAN_MIN_DELTAS",
    "SESSION_MIN_GAP_SECONDS",
    "SessionSplit",
    "TimeSession",
    "adaptive_gap_threshold_from_deltas",
    "adaptive_session_gaps_by_base",
    "default_session_gap_seconds",
    "format_temporal_axis",
    "format_time_range",
    "format_time_range_text",
    "format_time_sessions",
    "format_time_sessions_prose",
    "format_time_sessions_prose_sections",
    "preferred_time_base",
    "refine_with_subsec",
    "split_time_sessions",
    "temporal_axis_seconds",
    "temporal_base",
]
