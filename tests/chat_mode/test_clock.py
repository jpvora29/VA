"""Turning timeframe words into periods the data has, and saying when it moved them."""

from datetime import date, datetime

from core.chat_mode.clock import (
    get_current_datetime,
    read_period_phrase,
    resolve_period,
)
from core.chat_mode.contracts import DataCoverage

TODAY = date(2026, 11, 29)
TO_NOV_2025 = DataCoverage(latest_year=2025, grain="month", latest_position=11)
FULL_2025 = DataCoverage(latest_year=2025, grain="month", latest_position=12)


def test_the_current_datetime_can_be_pinned():
    pinned = datetime(2026, 1, 2, 3, 4)
    assert get_current_datetime(pinned) == pinned


def test_relative_phrases_read_against_the_calendar():
    assert read_period_phrase("this quarter", TODAY).first_quarter == 4
    assert read_period_phrase("last quarter", date(2026, 2, 1)).years == (2025,)
    assert read_period_phrase("last year", TODAY).years == (2025,)
    assert read_period_phrase("ytd", TODAY).to_date
    assert read_period_phrase("last 3 years", TODAY).years == (2024, 2025, 2026)
    assert read_period_phrase("2023-2025", TODAY).years == (2023, 2024, 2025)
    assert read_period_phrase("Q3 2024", TODAY).years == (2024,)
    assert read_period_phrase("h1 2025", TODAY).last_quarter == 2
    assert read_period_phrase("", TODAY) is None


def test_a_year_past_the_data_falls_back_to_the_latest_and_says_so():
    period = resolve_period("2026", TODAY, TO_NOV_2025)
    assert period.years == (2025,)
    assert period.label == "Jan–Nov 2025 (year to date)"
    assert "2026 is not in the data yet" in period.note
    assert "Nov 2025" in period.note


def test_this_quarter_past_the_data_uses_the_latest_quarter_reached():
    period = resolve_period("this quarter", TODAY, TO_NOV_2025)
    assert period.years == (2025,)
    assert (period.grain, period.first, period.last) == ("quarter", 4, 4)
    assert "Q4 2026 is not in the data yet" in period.note


def test_a_quarter_inside_the_data_is_kept_exactly():
    period = resolve_period("Q2 2025", TODAY, TO_NOV_2025)
    assert (period.first, period.last, period.label, period.note) == (
        2,
        2,
        "Q2 2025",
        "",
    )


def test_a_complete_past_year_is_a_plain_year():
    period = resolve_period("2024", TODAY, TO_NOV_2025)
    assert (period.years, period.label, period.grain) == ((2024,), "2024", "")


def test_no_phrase_means_the_latest_data_year_marked_as_a_default():
    period = resolve_period("", TODAY, TO_NOV_2025)
    assert period.source == "default"
    assert period.label == "Jan–Nov 2025 (year to date)"
    assert resolve_period("", TODAY, FULL_2025).label == "2025"
