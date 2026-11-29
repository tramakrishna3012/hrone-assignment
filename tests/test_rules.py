"""Unit tests for the pure business-rule helpers (R1-R5). No database needed."""
from datetime import datetime, timezone

import pytest

from app.main import (
    compute_attendance_date,
    compute_half_day,
    compute_late_minutes,
    compute_overtime,
    compute_work_hours,
    epoch_ms_to_dt,
    is_overnight_shift,
    round_half_up,
)
from tests.conftest import ist_ms


def utc(ms: int) -> datetime:
    return epoch_ms_to_dt(ms)


def test_epoch_ms_is_truncated_to_whole_seconds():
    dt = epoch_ms_to_dt(1_767_589_200_999)
    assert dt.microsecond == 0 and dt.tzinfo == timezone.utc


@pytest.mark.parametrize("value, expected", [(2.675, 2.68), (2.665, 2.67), (9.3333, 9.33), (None, None)])
def test_round_half_up_is_not_bankers_rounding(value, expected):
    assert round_half_up(value) == expected


def test_overnight_shift_detection():
    assert is_overnight_shift("22:00", "06:00")
    assert not is_overnight_shift("09:30", "18:30")


def test_day_shift_attendance_date_is_ist_date():
    # 00:30 IST on 6 Jan is still 5 Jan in UTC, but attendance uses the IST date
    assert compute_attendance_date(utc(ist_ms(2026, 1, 6, 0, 30)), "09:30", "18:30") == "2026-01-06"


def test_overnight_punch_after_midnight_belongs_to_previous_day():
    assert compute_attendance_date(utc(ist_ms(2026, 1, 6, 1, 0)), "22:00", "06:00") == "2026-01-05"
    assert compute_attendance_date(utc(ist_ms(2026, 1, 5, 22, 5)), "22:00", "06:00") == "2026-01-05"


@pytest.mark.parametrize(
    "hour, minute, second, expected",
    [
        (9, 30, 0, 0),     # on time
        (9, 40, 0, 0),     # exactly 10:00 of grace is not late
        (9, 40, 1, 10),    # strictly more than grace -> floor minutes since shift start
        (9, 45, 0, 15),
    ],
)
def test_late_minutes_grace_period(hour, minute, second, expected):
    punch = utc(ist_ms(2026, 1, 5, hour, minute, second))
    assert compute_late_minutes(punch, "09:30", "18:30", "2026-01-05") == expected


def test_work_hours_rounded_half_up():
    assert compute_work_hours(utc(ist_ms(2026, 1, 5, 9, 45)), utc(ist_ms(2026, 1, 5, 19, 5))) == 9.33


@pytest.mark.parametrize("out_h, out_m, expected", [(18, 59, 0), (19, 0, 30), (19, 5, 35)])
def test_overtime_counts_only_from_30_minutes(out_h, out_m, expected):
    punch_out = utc(ist_ms(2026, 1, 5, out_h, out_m))
    assert compute_overtime(punch_out, "18:30", "2026-01-05", "09:30") == expected


def test_overtime_for_overnight_shift_uses_next_day_shift_end():
    punch_out = utc(ist_ms(2026, 1, 6, 6, 45))
    assert compute_overtime(punch_out, "06:00", "2026-01-05", "22:00") == 45


@pytest.mark.parametrize("hours, expected", [(4.49, True), (4.5, False), (None, False)])
def test_half_day_threshold(hours, expected):
    assert compute_half_day(hours) is expected
