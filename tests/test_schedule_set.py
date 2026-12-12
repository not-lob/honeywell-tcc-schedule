"""Tests for the set_schedule flow against the fake portal (assumed API)."""

import datetime as dt
import logging

import pytest

from custom_components.honeywell.schedule import (
    async_get_schedule,
    async_set_schedule,
    validate_entries,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .fake_portal import PASSWORD, USERNAME, FakePortal, make_client

DEVICE = "1234567"
T = dt.time


async def _set(portal: FakePortal, entries, *, dry_run=False, client=None):
    return await async_set_schedule(
        client or make_client(portal),
        DEVICE,
        entries,
        limits={"heat": (10, 35), "cool": (10, 35)},
        dry_run=dry_run,
    )


def _calls(portal: FakePortal) -> list[str]:
    """Return 'METHOD Endpoint' for each recorded request."""
    endpoints = (
        "GetScheduleData",
        "EditScheduledPeriod",
        "SendSchedule",
        "DiscardChangesInSchedule",
    )
    return [
        f"{r.method.upper()} {next(e for e in endpoints if e in r.path)}"
        for r in portal.requests
    ]


@pytest.mark.parametrize(
    ("day", "count"), [("weekdays", 5), ("weekends", 2), ("all", 7), ("wed", 1)]
)
async def test_day_expansion_edits_each_day_once(day: str, count: int) -> None:
    """weekdays/weekends/all/single day expand and each period is edited once."""
    portal = FakePortal()
    result = await _set(
        portal, [{"day": day, "period": "wake", "start": T(6, 30), "heat": 21.0}]
    )
    edits = [r for r in portal.requests if r.method == "post" and "Edit" in r.path]
    assert len(edits) == count
    assert len(result.diff) == count
    sends = [r for r in portal.requests if "SendSchedule" in r.path]
    assert len(sends) == 1
    # SendSchedule comes after all edits; a re-read comes last
    last_edit = max(i for i, r in enumerate(portal.requests) if "Edit" in r.path)
    send_idx = next(
        i for i, r in enumerate(portal.requests) if "SendSchedule" in r.path
    )
    assert send_idx > last_edit
    assert "GetScheduleData" in portal.requests[-1].path
    assert sends[0].query == f"deviceId={DEVICE}"
    # the re-read schedule reflects the change, only for expanded days
    changed = [p for p in result.schedule.periods if p.start_minutes == 390]
    assert len(changed) == count
    assert all(p.heat == 21.0 for p in changed)
    assert all(p.cool == 25.0 for p in changed)  # untouched field preserved


async def test_weekday_set_leaves_weekend_alone() -> None:
    """Weekend periods keep their original values."""
    portal = FakePortal()
    await _set(portal, [{"day": "weekdays", "period": "sleep", "cool": 24.0}])
    by_id = {p["PeriodID"]: p for p in portal.committed}
    assert by_id["0_3"]["CoolSetpoint"] == 24.0
    assert by_id["4_3"]["CoolSetpoint"] == 24.0
    assert by_id["5_3"]["CoolSetpoint"] == 26.0
    assert by_id["6_3"]["CoolSetpoint"] == 26.0


async def test_noop_diff_makes_no_writes() -> None:
    """Requesting the current values changes nothing and posts nothing."""
    portal = FakePortal()
    result = await _set(
        portal,
        [
            {
                "day": "all",
                "period": "wake",
                "start": T(6, 0),
                "heat": 20.0,
                "cool": 25.0,
            }
        ],
    )
    assert result.diff == []
    assert result.as_dict("C")["changed"] is False
    assert _calls(portal) == ["POST GetScheduleData"]
    assert portal.writes() == []


async def test_noop_with_string_setpoints_and_other_start_shapes() -> None:
    """Equal values are no-ops regardless of the payload's shapes."""
    portal = FakePortal(start_shape="string_12h", temps_as_strings=True)
    result = await _set(
        portal, [{"day": "mon", "period": "return", "start": T(18, 0), "heat": 21}]
    )
    assert result.diff == []


async def test_only_changed_fields_and_periods_are_edited() -> None:
    """Fields equal to the current value are omitted from the diff."""
    portal = FakePortal()
    result = await _set(
        portal,
        [
            {"day": "mon", "period": "wake", "start": T(6, 0), "heat": 22.0},
            {"day": "tue", "period": "wake", "start": T(6, 0), "heat": 20.0},
        ],
    )
    [entry] = [c.as_dict() for c in result.diff]
    assert entry["period_id"] == "0_0"
    assert entry["changes"] == {"heat": {"from": 20.0, "to": 22.0}}
    assert (
        len([r for r in portal.requests if "Edit" in r.path and r.method == "post"])
        == 1
    )


async def test_later_entries_override_earlier_ones() -> None:
    """Overlapping entries merge; each period is still edited once."""
    portal = FakePortal()
    result = await _set(
        portal,
        [
            {"day": "all", "period": "wake", "start": T(6, 30)},
            {"day": "mon", "period": "wake", "start": T(7, 0)},
        ],
    )
    assert len(result.diff) == 7
    starts = {
        p.day: p.start_minutes for p in result.schedule.periods if p.period == "wake"
    }
    assert starts[0] == 420
    assert all(v == 390 for k, v in starts.items() if k != 0)


async def test_dry_run_makes_no_writes() -> None:
    """dry_run only reads the schedule and returns the diff."""
    portal = FakePortal()
    result = await _set(
        portal,
        [{"day": "weekdays", "period": "wake", "start": T(6, 30), "heat": 21.0}],
        dry_run=True,
    )
    assert _calls(portal) == ["POST GetScheduleData"]
    assert portal.writes() == []
    assert portal.pending == {}
    assert len(result.diff) == 5
    data = result.as_dict("C")
    assert data["dry_run"] is True
    assert data["changed"] is False
    assert data["diff"][0]["changes"]["start"] == {"from": "06:00", "to": "06:30"}
    assert data["schedule"]["periods"][0]["start"] == "06:00"


async def test_mid_way_failure_discards_and_raises() -> None:
    """A failed edit calls DiscardChangesInSchedule, never SendSchedule."""
    portal = FakePortal()
    portal.fail_edit_number = 3
    with pytest.raises(HomeAssistantError) as err:
        await _set(portal, [{"day": "weekdays", "period": "wake", "start": T(6, 30)}])
    assert err.value.translation_key == "schedule_write_failed"
    assert not any("SendSchedule" in r.path for r in portal.requests)
    discards = [r for r in portal.requests if "DiscardChangesInSchedule" in r.path]
    assert len(discards) == 1
    assert portal.requests[-1] is discards[0]
    assert portal.pending == {}
    wake = [p for p in portal.committed if p["PeriodType"] == 0]
    assert all(p["StartTime"] == {"Hours": 6, "Minutes": 0} for p in wake)


async def test_send_failure_discards_too() -> None:
    """A failing SendSchedule also discards pending edits."""
    portal = FakePortal()
    portal.fail_send = True
    with pytest.raises(HomeAssistantError) as err:
        await _set(portal, [{"day": "mon", "period": "wake", "heat": 22.0}])
    assert err.value.translation_key == "schedule_write_failed"
    assert "DiscardChangesInSchedule" in portal.requests[-1].path
    assert portal.pending == {}


async def test_discard_failure_is_reported() -> None:
    """If discarding fails as well, the error says changes may remain pending."""
    portal = FakePortal()
    portal.fail_edit_number = 1
    portal.fail_discard = True
    with pytest.raises(HomeAssistantError) as err:
        await _set(portal, [{"day": "mon", "period": "wake", "heat": 22.0}])
    assert err.value.translation_key == "schedule_write_failed_not_discarded"


async def test_verify_failure_after_send() -> None:
    """If the final re-read fails the error says the changes were sent."""
    portal = FakePortal()
    portal.fail_reread = True
    with pytest.raises(HomeAssistantError) as err:
        await _set(portal, [{"day": "mon", "period": "wake", "heat": 22.0}])
    assert err.value.translation_key == "schedule_verify_failed"
    assert portal.committed[0]["HeatSetpoint"] == 22.0


@pytest.mark.parametrize("kind", ["401", "login_page"])
async def test_auth_expiry_relogins_once_and_retries(kind: str) -> None:
    """An expired session triggers exactly one login and one retry."""
    portal = FakePortal()
    portal.expire_next = kind
    schedule = await async_get_schedule(make_client(portal), DEVICE)
    assert portal.logins == 1
    assert len(schedule.periods) == 28
    assert _calls(portal) == ["POST GetScheduleData", "POST GetScheduleData"]


async def test_auth_expiry_mid_edit_retries_that_request_only() -> None:
    """Expiry on the form POST re-logs in and retries just that call."""
    portal = FakePortal()
    client = make_client(portal)
    real_handle = portal.handle
    state = {"seen_post": False}

    async def handle(method, url, data, headers):
        if method == "post" and "EditScheduledPeriod" in url and not state["seen_post"]:
            state["seen_post"] = True
            portal.expire_next = "401"
        return await real_handle(method, url, data, headers)

    portal.handle = handle
    await _set(portal, [{"day": "mon", "period": "wake", "heat": 22.0}], client=client)
    assert portal.logins == 1
    assert portal.committed[0]["HeatSetpoint"] == 22.0
    posts = [r for r in portal.requests if r.method == "post" and "Edit" in r.path]
    assert len(posts) == 2  # first got 401, second succeeded


async def test_auth_failure_after_relogin_gives_up() -> None:
    """If the retry is still unauthorised we stop after one login."""
    portal = FakePortal()
    portal.expire_always = True
    with pytest.raises(HomeAssistantError) as err:
        await async_get_schedule(make_client(portal), DEVICE)
    assert err.value.translation_key == "schedule_auth_failed"
    assert portal.logins == 1
    assert len(portal.requests) == 2


async def test_login_failure_is_reported() -> None:
    """A failing re-login surfaces as an auth error."""
    import aiosomecomfort  # noqa: PLC0415

    portal = FakePortal()
    portal.expire_next = "401"
    client = make_client(portal)
    client.login.side_effect = aiosomecomfort.AuthError("nope")
    with pytest.raises(HomeAssistantError) as err:
        await async_get_schedule(client, DEVICE)
    assert err.value.translation_key == "schedule_auth_failed"


@pytest.mark.parametrize(
    ("entry", "key"),
    [
        ({"day": "mon", "period": "wake", "start": T(6, 40)}, "schedule_invalid_start"),
        (
            {"day": "mon", "period": "wake", "start": T(6, 30, 5)},
            "schedule_invalid_start",
        ),
        (
            {"day": "mon", "period": "wake", "heat": 36.0},
            "schedule_invalid_temperature",
        ),
        ({"day": "mon", "period": "wake", "cool": 9.9}, "schedule_invalid_temperature"),
        ({"day": "mon", "period": "wake"}, "schedule_nothing_to_change"),
    ],
)
async def test_validation_errors_make_no_requests(entry, key) -> None:
    """Invalid input is rejected before the portal is contacted."""
    portal = FakePortal()
    with pytest.raises(ServiceValidationError) as err:
        await _set(portal, [entry])
    assert err.value.translation_key == key
    assert portal.requests == []


async def test_missing_period_is_a_validation_error_without_writes() -> None:
    """A period that is not in the thermostat's schedule is reported."""
    portal = FakePortal()
    portal.committed = [p for p in portal.committed if p["PeriodID"] != "0_1"]
    with pytest.raises(ServiceValidationError) as err:
        await _set(portal, [{"day": "mon", "period": "leave", "heat": 18.0}])
    assert err.value.translation_key == "schedule_period_not_found"
    assert portal.writes() == []


async def test_credentials_and_tokens_never_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Debug logging of a full edit contains no credentials or CSRF tokens."""
    caplog.set_level(logging.DEBUG)
    portal = FakePortal()
    portal.expire_next = "401"
    await _set(portal, [{"day": "mon", "period": "wake", "start": T(6, 30)}])
    assert "GetScheduleData raw response" in caplog.text  # debug logging active
    assert PASSWORD not in caplog.text
    assert USERNAME not in caplog.text
    assert "tok&en==" not in caplog.text


async def test_validation_uses_per_setpoint_limits() -> None:
    """Heat and cool are each checked against their own range."""
    limits = {"heat": (20, 35), "cool": (10, 20)}
    ok = validate_entries([{"day": "mon", "period": "wake", "cool": 15}], limits)
    assert ok[0]["cool"] == 15
    with pytest.raises(ServiceValidationError):
        validate_entries([{"day": "mon", "period": "wake", "heat": 15}], limits)
