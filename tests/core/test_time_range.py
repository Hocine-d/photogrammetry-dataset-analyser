"""Tests des plages et sessions temporelles — façade ``gui.time_range`` (sans Qt).

Les classes ``TestTimeRangeFormatting`` et ``TestTimeRangeSessions`` testent
``core/time_range.py`` (module pur) à travers sa façade de compatibilité
``gui/time_range.py``. Aucun import PySide6 n'est nécessaire.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from gui.time_range import (
    MAX_PROFILE_SESSIONS,
    SESSION_MIN_GAP_SECONDS,
    format_time_range,
    format_time_sessions,
    split_time_sessions,
)
from tests.factories import make_photo


class TestTimeRangeFormatting:
    TODAY = date(2026, 12, 31)

    @staticmethod
    def at(
        day: int, month: int, year: int,
        hour: int = 10, minute: int = 0, second: int = 0,
    ):
        return datetime(year, month, day, hour, minute, second)

    def test_zero_dated_is_grey(self) -> None:
        photos = (make_photo("a.jpg"), make_photo("b.jpg"))
        assert format_time_range(photos, today=self.TODAY) == (
            "<span style='color:#9aa3b2;'>Aucune</span>"
        )

    def test_single_instant(self) -> None:
        photos = (make_photo("a.jpg", datetime_original=self.at(1, 1, 2026)),)
        assert format_time_range(photos, today=self.TODAY) == "01/01/2026 10:00"

    def test_same_day_with_seconds(self) -> None:
        photos = (
            make_photo("a.jpg", datetime_original=self.at(16, 5, 2026, 11, 41, 12)),
            make_photo("b.jpg", datetime_original=self.at(16, 5, 2026, 11, 41, 48)),
        )
        assert format_time_range(photos, today=self.TODAY) == (
            "16/05/2026 11:41:12 → 11:41:48 (36 s)"
        )

    def test_sub_second_span_is_a_single_instant(self) -> None:
        photos = (
            make_photo(
                "a.jpg",
                datetime_original=datetime(2026, 5, 16, 11, 41, 12, 200000),
            ),
            make_photo(
                "b.jpg",
                datetime_original=datetime(2026, 5, 16, 11, 41, 12, 700000),
            ),
        )
        assert format_time_range(photos, today=self.TODAY) == "16/05/2026 11:41"

    def test_short_overnight_span_includes_seconds(self) -> None:
        photos = (
            make_photo("a.jpg", datetime_original=self.at(16, 5, 2026, 23, 59, 30)),
            make_photo("b.jpg", datetime_original=self.at(17, 5, 2026, 0, 0, 10)),
        )
        assert format_time_range(photos, today=self.TODAY) == (
            "16/05/2026 23:59:30 → 17/05 00:00:10 (40 s)"
        )

    def test_same_day_without_seconds(self) -> None:
        photos = (
            make_photo("a.jpg", datetime_original=self.at(16, 5, 2026, 11, 41)),
            make_photo("b.jpg", datetime_original=self.at(16, 5, 2026, 14, 26)),
        )
        assert format_time_range(photos, today=self.TODAY) == (
            "16/05/2026 11:41 → 14:26 (2 h 45)"
        )

    def test_overnight_span(self) -> None:
        photos = (
            make_photo("a.jpg", datetime_original=self.at(16, 5, 2026, 23, 0)),
            make_photo("b.jpg", datetime_original=self.at(17, 5, 2026, 1, 0)),
        )
        assert format_time_range(photos, today=self.TODAY) == (
            "16/05/2026 23:00 → 17/05 01:00 (2 h)"
        )

    def test_multi_day_span(self) -> None:
        photos = (
            make_photo("a.jpg", datetime_original=self.at(16, 5, 2026, 10, 0)),
            make_photo("b.jpg", datetime_original=self.at(18, 5, 2026, 10, 0)),
        )
        assert format_time_range(photos, today=self.TODAY) == (
            "16/05/2026 → 18/05/2026 (2 j)"
        )

    def test_long_span_is_amber_without_duration(self) -> None:
        photos = (
            make_photo("a.jpg", datetime_original=self.at(1, 1, 2026, 10, 0)),
            make_photo("b.jpg", datetime_original=self.at(31, 3, 2026, 10, 0)),
        )
        assert format_time_range(photos, today=self.TODAY) == (
            "<span style='color:#f59e0b;'>01/01/2026 → 31/03/2026</span>"
        )

    def test_multi_year_span_is_amber_without_duration(self) -> None:
        photos = (
            make_photo("a.jpg", datetime_original=self.at(1, 1, 2025, 10, 0)),
            make_photo("b.jpg", datetime_original=self.at(31, 12, 2026, 10, 0)),
        )
        assert format_time_range(photos, today=self.TODAY) == (
            "<span style='color:#f59e0b;'>01/01/2025 → 31/12/2026</span>"
        )

    def test_partially_undated(self) -> None:
        photos = (
            make_photo("a.jpg", datetime_original=self.at(1, 1, 2026)),
            make_photo("b.jpg"),
            make_photo("c.jpg"),
        )
        assert format_time_range(photos, today=self.TODAY) == (
            "01/01/2026 10:00 "
            "<span style='color:#f59e0b;'>(+ 2 sans date)</span>"
        )

    def test_suspicious_year_2000(self) -> None:
        photos = (make_photo("a.jpg", datetime_original=self.at(1, 1, 2000)),)
        assert format_time_range(photos, today=self.TODAY) == (
            "01/01/2000 10:00 "
            "<span style='color:#f59e0b;'>· horloge suspecte ?</span>"
        )

    def test_future_date_is_suspicious(self) -> None:
        photos = (make_photo("a.jpg", datetime_original=self.at(2, 1, 2027)),)
        assert format_time_range(photos, today=self.TODAY) == (
            "02/01/2027 10:00 "
            "<span style='color:#f59e0b;'>· horloge suspecte ?</span>"
        )

    def test_mixed_naive_and_aware_bases(self) -> None:
        photos = (
            make_photo("a.jpg", datetime_original=self.at(1, 1, 2026, 10, 0)),
            make_photo(
                "b.jpg",
                datetime_original=datetime(2026, 1, 1, 11, 0, tzinfo=UTC),
            ),
        )
        assert format_time_range(photos, today=self.TODAY) == (
            "<span style='color:#f59e0b;'>"
            "Fuseaux mixtes (1 sans / 1 avec)</span>"
        )

    def test_mixed_bases_with_undated_and_suspicious(self) -> None:
        photos = (
            make_photo("a.jpg", datetime_original=self.at(1, 1, 2000)),
            make_photo(
                "b.jpg",
                datetime_original=datetime(2000, 1, 1, 11, 0, tzinfo=UTC),
            ),
            make_photo("c.jpg"),
        )
        assert format_time_range(photos, today=self.TODAY) == (
            "<span style='color:#f59e0b;'>"
            "Fuseaux mixtes (1 sans / 1 avec)</span> "
            "<span style='color:#f59e0b;'>"
            "(+ 1 sans date) · horloge suspecte ?</span>"
        )


class TestTimeRangeSessions:
    TODAY = date(2026, 12, 31)

    @staticmethod
    def at(
        day: int, month: int, year: int,
        hour: int = 10, minute: int = 0, second: int = 0,
    ) -> datetime:
        return datetime(year, month, day, hour, minute, second)

    def test_constant_floor_is_30_minutes(self) -> None:
        assert SESSION_MIN_GAP_SECONDS == 1800.0

    def test_single_session_uses_compact_range(self) -> None:
        photos = (
            make_photo("a.jpg", datetime_original=self.at(16, 5, 2026, 10, 0)),
            make_photo("b.jpg", datetime_original=self.at(16, 5, 2026, 10, 20)),
        )
        assert format_time_sessions(photos, today=self.TODAY) == (
            "16/05/2026 10:00 → 10:20 (20 min)",
        )

    def test_undated_only_photos_produce_no_session_line(self) -> None:
        photos = (make_photo("a.jpg"), make_photo("b.jpg"))
        assert format_time_sessions(photos, today=self.TODAY) == ()

    def test_30_minute_floor_splits_strictly_above(self) -> None:
        photos = (
            make_photo("a.jpg", datetime_original=self.at(16, 5, 2026, 10, 0)),
            make_photo("b.jpg", datetime_original=self.at(16, 5, 2026, 10, 30)),
        )
        assert format_time_sessions(photos, today=self.TODAY) == (
            "16/05/2026 10:00 → 10:30 (30 min)",
        )

        split_photos = (
            make_photo("a.jpg", datetime_original=self.at(16, 5, 2026, 10, 0)),
            make_photo("b.jpg", datetime_original=self.at(16, 5, 2026, 10, 31)),
        )
        assert format_time_sessions(split_photos, today=self.TODAY) == (
            "Session 1 · 1 photographie : 16/05/2026 10:00",
            "Session 2 · 1 photographie : 16/05/2026 10:31",
        )

    def test_adaptive_median_overrides_floor(self) -> None:
        times = (
            self.at(16, 5, 2026, 8, 0),
            self.at(16, 5, 2026, 8, 20),
            self.at(16, 5, 2026, 8, 40),
            self.at(16, 5, 2026, 9, 0),
            self.at(16, 5, 2026, 10, 0),
            self.at(16, 5, 2026, 11, 30),
        )
        photos = tuple(
            make_photo(f"{index}.jpg", datetime_original=moment)
            for index, moment in enumerate(times)
        )
        assert format_time_sessions(photos, today=self.TODAY) == (
            "Session 1 · 5 photographies : 16/05/2026 08:00 → 10:00 (2 h)",
            "Session 2 · 1 photographie : 16/05/2026 11:30",
        )

    def test_suspicious_dates_and_undated_are_flagged_separately(self) -> None:
        photos = (
            make_photo("a.jpg", datetime_original=self.at(16, 5, 2026, 10, 0)),
            make_photo("b.jpg", datetime_original=self.at(16, 5, 2026, 10, 5)),
            make_photo("old.jpg", datetime_original=self.at(1, 1, 2000, 10, 0)),
            make_photo("future.jpg", datetime_original=self.at(2, 1, 2027, 10, 0)),
            make_photo("undated.jpg"),
        )
        assert format_time_sessions(photos, today=self.TODAY) == (
            "16/05/2026 10:00 → 10:05 (5 min)",
            "<span style='color:#f59e0b;'>1 photographie sans date</span>",
            "<span style='color:#f59e0b;'>2 dates suspectes ignorées</span>",
        )

        only_suspicious = (
            make_photo("old.jpg", datetime_original=self.at(1, 1, 2000, 10, 0)),
        )
        assert format_time_sessions(only_suspicious, today=self.TODAY) == (
            (
                "<span style='color:#f59e0b;'>"
                "1 date suspecte ignorée : 01/01/2000</span>"
            ),
        )

    def test_mixed_bases_use_dashboard_message(self) -> None:
        photos = (
            make_photo("a.jpg", datetime_original=self.at(16, 5, 2026, 10, 0)),
            make_photo(
                "b.jpg",
                datetime_original=datetime(2026, 5, 16, 11, 0, tzinfo=UTC),
            ),
            make_photo("undated.jpg"),
        )
        assert format_time_sessions(photos, today=self.TODAY) == (
            (
                "<span style='color:#f59e0b;'>"
                "Fuseaux mixtes (1 sans / 1 avec)</span>"
            ),
            "<span style='color:#f59e0b;'>1 photographie sans date</span>",
        )

    def test_sessions_are_capped_with_remaining_count(self) -> None:
        base = datetime(2026, 5, 16, 0, 0)
        photos = tuple(
            make_photo(
                f"cluster_{cluster}_{offset}.jpg",
                datetime_original=base
                + timedelta(hours=2 * cluster, minutes=offset),
            )
            for cluster in range(MAX_PROFILE_SESSIONS + 2)
            for offset in (0, 1)
        )
        lines = format_time_sessions(photos, today=self.TODAY)
        assert len(lines) == MAX_PROFILE_SESSIONS + 1
        assert lines[0].startswith("Session 1 · 2 photographies : ")
        assert lines[MAX_PROFILE_SESSIONS - 1].startswith(
            f"Session {MAX_PROFILE_SESSIONS} · 2 photographies : "
        )
        assert lines[-1] == (
            "<span style='color:#9aa3b2;'>+ 2 autres sessions</span>"
        )

    def test_split_time_sessions_exposes_counts_and_bases(self) -> None:
        photos = (
            make_photo("a.jpg", datetime_original=self.at(16, 5, 2026, 10, 0)),
            make_photo("b.jpg", datetime_original=self.at(16, 5, 2026, 10, 0, 10)),
            make_photo(
                "aware.jpg",
                datetime_original=datetime(2026, 5, 16, 11, 0, tzinfo=UTC),
            ),
            make_photo("old.jpg", datetime_original=self.at(1, 1, 2000, 10, 0)),
            make_photo("undated.jpg"),
        )
        split = split_time_sessions(photos, today=self.TODAY)
        assert split.mixed_bases is True
        assert split.naive_count == 3
        assert split.aware_count == 1
        assert split.undated_count == 1
        assert split.suspicious_dates == (self.at(1, 1, 2000, 10, 0),)
        assert [(session.base, len(session.photos)) for session in split.sessions] == [
            ("naive", 2),
            ("offset-aware", 1),
        ]
