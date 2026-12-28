"""Horaires : module pur, sans Docker ni fichier."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from majordome.schedule import Decision, Manual, decide, next_start, parse_manual, parse_schedule, window_at

TZ = ZoneInfo("Europe/Paris")
ALL = [1, 2, 3, 4, 5, 6, 7]
NIGHT = parse_schedule({"days": ALL, "start": "02:00", "end": "06:00"})
DAY = parse_schedule({"days": [1, 2, 3, 4, 5], "start": "08:00", "end": "23:00"})
LATE = parse_schedule({"days": [5], "start": "22:00", "end": "06:00"})      # vendredi soir


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


NOW = utc("2026-12-28T12:00")        # un lundi, 13:00 à Paris


def test_no_schedule_follows_desired():
    assert decide("up", None, None, NOW, TZ) == Decision("up", "desired", None)
    assert decide("down", None, None, NOW, TZ) == Decision("down", "desired", None)


def test_window_bounds():                            # début inclus, fin exclue
    assert decide("up", DAY, None, utc("2026-12-28T06:59"), TZ).state == "down"
    assert decide("up", DAY, None, utc("2026-12-28T07:00"), TZ) == Decision("up", "schedule", utc("2026-12-28T22:00"))
    assert decide("up", DAY, None, utc("2026-12-28T22:00"), TZ) == Decision("down", "schedule", utc("2026-12-29T07:00"))


def test_next_start_skips_unlisted_days():
    assert next_start(DAY, utc("2027-01-01T22:00"), TZ) == utc("2027-01-04T07:00")   # vendredi soir → lundi


def test_window_over_midnight_belongs_to_start_day():
    assert window_at(LATE, utc("2027-01-02T03:00"), TZ) == (utc("2027-01-01T21:00"), utc("2027-01-02T05:00"))
    assert window_at(LATE, utc("2027-01-03T03:00"), TZ) is None


def test_stop_lasts_until_next_window():
    m = Manual("down", utc("2026-12-28T10:00"), None)
    assert decide("up", DAY, m, NOW, TZ) == Decision("down", "manual", utc("2026-12-29T07:00"))
    assert decide("up", DAY, m, utc("2026-12-29T07:00"), TZ).state == "up"


def test_timed_start_expires():
    m = Manual("up", utc("2026-12-28T23:00"), utc("2026-12-29T00:00"))
    assert decide("down", None, m, utc("2026-12-28T23:30"), TZ) == Decision("up", "manual", utc("2026-12-29T00:00"))
    assert decide("down", None, m, utc("2026-12-29T00:00"), TZ).state == "down"


def test_timed_start_is_taken_over_by_the_window():
    m = Manual("up", utc("2026-12-28T06:30"), utc("2026-12-28T07:30"))
    assert decide("up", DAY, m, utc("2026-12-28T07:30"), TZ).state == "up"


def test_untimed_start_outlives_window():
    m = Manual("up", NOW, None)
    assert decide("up", DAY, m, utc("2026-12-28T22:30"), TZ) == Decision("up", "manual", None)


@pytest.mark.parametrize("day, hours", [("2027-03-28", 3), ("2027-10-31", 5)])
def test_dst_gap_and_fold_give_one_window(day, hours):
    start = datetime.fromisoformat(day).replace(tzinfo=TZ).astimezone(timezone.utc)
    seen = [window_at(NIGHT, start + timedelta(minutes=i), TZ) for i in range(24 * 60)]
    inside = [w for w in seen if w]
    assert len(set(inside)) == 1 and len(inside) == hours * 60


@pytest.mark.parametrize("doc", [
    None, {}, {"days": [], "start": "02:00", "end": "06:00"}, {"days": [8], "start": "02:00", "end": "06:00"},
    {"days": [True], "start": "02:00", "end": "06:00"}, {"days": [1], "start": "2h", "end": "06:00"},
    {"days": [1], "start": "06:00", "end": "06:00"}, {"days": [1], "start": 1320, "end": "06:00"},
    {"days": [1], "start": "24:00", "end": "06:00"}, {"days": "1", "start": "02:00", "end": "06:00"},
    {"days": [1], "start": "02:00", "end": "06:00", "extra": 1}])
def test_invalid_schedule(doc):
    with pytest.raises(ValueError, match="horaire"):
        parse_schedule(doc)


@pytest.mark.parametrize("doc", [None, {"state": "on", "at": "2026-12-28T21:00:00+01:00"}, {"state": "up"},
                                 {"state": "up", "at": "hier"}, {"state": "up", "at": "2026-12-28T21:00:00"}])
def test_invalid_manual(doc):
    with pytest.raises(ValueError, match="commande manuelle"):
        parse_manual(doc)


def test_parse_manual():
    m = parse_manual({"state": "up", "at": "2026-12-28T21:00:00+01:00", "until": "2026-12-28T22:00:00+01:00"})
    assert m == Manual("up", utc("2026-12-28T20:00"), utc("2026-12-28T21:00"))
