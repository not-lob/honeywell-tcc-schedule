"""Tests for schedule parsing (fixtures are assumed shapes, not observed)."""

import pytest

from custom_components.honeywell.schedule import (
    DAY_ORDER,
    expand_days,
    format_hhmm,
    normalize_schedule,
    parse_start_time,
    parse_temperature,
    redact_raw,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .schedule_fixtures import START_SHAPES, make_period, make_schedule, wrap


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"Hours": 6, "Minutes": 30}, 390),
        ({"hours": "6", "minutes": "30"}, 390),
        ({"Hours": 22}, 1320),
        ("06:30", 390),
        ("6:30", 390),
        ("06:30:00", 390),
        ("6:30 AM", 390),
        ("6:30 PM", 1110),
        ("12:00 AM", 0),
        ("12:15 PM", 735),
        ("06:30 pm", 1110),
        (390, 390),
        (390.0, 390),
        ("390", 390),
        (0, 0),
        (None, None),
        ("", None),
        ("soon", None),
        ("25:99", None),
        ("13:00 PM", None),
        ({"Hours": "x", "Minutes": 0}, None),
        (True, None),
        ([], None),
        (99999, None),
    ],
)
def test_parse_start_time(value, expected) -> None:
    """Every plausible StartTime shape parses to minutes since midnight."""
    assert parse_start_time(value) == expected


@pytest.mark.parametrize("shape", START_SHAPES)
@pytest.mark.parametrize("temps_as_strings", [False, True])
def test_normalize_each_start_shape(shape: str, temps_as_strings: bool) -> None:
    """All start shapes and numeric/str setpoints normalise identically."""
    periods = normalize_schedule(
        wrap(make_schedule(start_shape=shape, temps_as_strings=temps_as_strings))
    )
    assert len(periods) == 28
    first = periods[0].as_dict()
    assert first == {
        "period_id": "0_0",
        "day": 0,
        "day_name": DAY_ORDER[0],
        "period": "wake",
        "start": "06:00",
        "heat": 20.0,
        "cool": 25.0,
        "fan": "Auto",
        "enabled": True,
    }
    assert [p.period for p in periods[:4]] == ["wake", "leave", "return", "sleep"]
    assert periods[3].as_dict()["start"] == "22:00"


def test_normalize_tolerates_missing_and_odd_keys() -> None:
    """Missing keys, wrong types and flags do not crash the parser."""
    raw = {
        "Schedule": {
            "SchedulePeriods": [
                "garbage",
                {"PeriodID": "1_2"},  # only an id: day/type derived from it
                {"Day": 2, "PeriodType": 1, "StartTime": "nope", "HeatSetpoint": "x"},
                {
                    "PeriodID": "3_0",
                    "Day": "Tue",
                    "PeriodType": "Sleep",
                    "StartTime": {"Hours": 5, "Minutes": 45},
                    "IsCancelled": "true",
                },
                {"Foo": "bar"},  # no id and nothing to derive one from
                {"PeriodID": "4_3", "Enabled": False},
            ]
        }
    }
    periods = {p.period_id: p for p in normalize_schedule(raw)}
    assert set(periods) == {"1_2", "2_1", "3_0", "4_3"}
    assert (periods["1_2"].day, periods["1_2"].period) == (1, "return")
    assert periods["1_2"].start_minutes is None
    assert periods["2_1"].heat is None
    assert periods["2_1"].start_minutes is None
    assert (periods["3_0"].day, periods["3_0"].period) == (1, "sleep")
    assert periods["3_0"].enabled is False
    assert periods["3_0"].start_minutes == 345
    assert periods["4_3"].enabled is False


@pytest.mark.parametrize(
    "raw",
    [None, [], "x", {}, {"Schedule": None}, {"Schedule": {"SchedulePeriods": "no"}}],
)
def test_normalize_unparseable(raw) -> None:
    """A payload without a period list raises a clear error."""
    with pytest.raises(HomeAssistantError) as err:
        normalize_schedule(raw)
    assert err.value.translation_key == "schedule_unparseable"


def test_normalize_accepts_unwrapped_period_list() -> None:
    """SchedulePeriods directly at the top level is tolerated."""
    raw = {"SchedulePeriods": [make_period(0, 0)]}
    assert len(normalize_schedule(raw)) == 1


def test_parse_temperature() -> None:
    """Setpoints may be numbers or strings."""
    assert parse_temperature(20) == 20.0
    assert parse_temperature(" 20.5 ") == 20.5
    assert parse_temperature("n/a") is None
    assert parse_temperature(None) is None
    assert parse_temperature(True) is None


def test_format_hhmm() -> None:
    """Minutes render as HH:MM."""
    assert format_hhmm(390) == "06:30"
    assert format_hhmm(None) is None


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("mon", [0]),
        ("sun", [6]),
        ("weekdays", [0, 1, 2, 3, 4]),
        ("weekends", [5, 6]),
        ("all", [0, 1, 2, 3, 4, 5, 6]),
    ],
)
def test_expand_days(spec: str, expected: list[int]) -> None:
    """Day selectors expand to indices into DAY_ORDER."""
    assert expand_days(spec) == [DAY_ORDER.index(DAY_ORDER[i]) for i in expected]


def test_expand_days_invalid() -> None:
    """Unknown day selectors are validation errors."""
    with pytest.raises(ServiceValidationError):
        expand_days("someday")


def test_redact_raw() -> None:
    """Identifiers are hidden without touching schedule values."""
    raw = {
        "DeviceID": 1234567,
        "Schedule": {"Note": "dev 1234567 here", "n": [1], "Dev": 1234567},
    }
    assert redact_raw(raw, [1234567]) == {
        "DeviceID": "**REDACTED**",
        "Schedule": {"Note": "dev **REDACTED** here", "n": [1], "Dev": "**REDACTED**"},
    }
