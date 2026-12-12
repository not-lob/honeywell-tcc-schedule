"""Service-level tests for get_schedule / set_schedule (fake portal, assumed API)."""

from unittest.mock import MagicMock

import probatio
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.honeywell.const import DOMAIN
from custom_components.honeywell.services import HoneywellService
from homeassistant.const import TargetKey
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from . import init_integration
from .fake_portal import FakePortal, make_client

ENTITY_ID = "climate.device1"


@pytest.fixture
def portal() -> FakePortal:
    """Return a fake portal."""
    return FakePortal()


@pytest.fixture
async def entry(
    hass: HomeAssistant,
    device: MagicMock,
    config_entry: MockConfigEntry,
    portal: FakePortal,
) -> MockConfigEntry:
    """Set up the integration and point it at the fake portal."""
    device.system_mode = "heat"  # limits become 20..35 (device unit C)
    await init_integration(hass, config_entry)
    config_entry.runtime_data.client = make_client(portal)
    return config_entry


async def _call(hass: HomeAssistant, service: str, data: dict, **kwargs):
    return await hass.services.async_call(
        DOMAIN,
        service,
        {TargetKey.ENTITY_ID: ENTITY_ID, **data},
        blocking=True,
        **kwargs,
    )


async def test_get_schedule_returns_normalised_and_raw(
    hass: HomeAssistant, entry: MockConfigEntry, portal: FakePortal
) -> None:
    """get_schedule is response-only and returns normalised data plus raw."""
    response = await _call(
        hass, HoneywellService.GET_SCHEDULE, {}, return_response=True
    )
    data = response[ENTITY_ID]
    assert data["temperature_unit"] == "C"
    assert data["day_order"][0] == "mon"
    assert len(data["periods"]) == 28
    assert data["periods"][0]["start"] == "06:00"
    assert data["raw"]["Schedule"]["SchedulePeriods"][0]["PeriodID"] == "0_0"


async def test_get_schedule_requires_response(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Calling the response-only action without return_response is refused."""
    with pytest.raises(ServiceValidationError):
        await _call(hass, HoneywellService.GET_SCHEDULE, {})


async def test_set_schedule_with_and_without_response(
    hass: HomeAssistant, entry: MockConfigEntry, portal: FakePortal
) -> None:
    """set_schedule works with an optional response."""
    periods = [{"day": "weekdays", "period": "wake", "start": "06:30:00", "heat": 21}]
    response = await _call(
        hass, HoneywellService.SET_SCHEDULE, {"periods": periods}, return_response=True
    )
    data = response[ENTITY_ID]
    assert data["dry_run"] is False
    assert data["changed"] is True
    assert len(data["diff"]) == 5
    assert data["diff"][0]["changes"]["start"] == {"from": "06:00", "to": "06:30"}
    assert data["schedule"]["periods"][0]["start"] == "06:30"
    assert portal.committed[0]["HeatSetpoint"] == 21.0

    # same values again, no response requested: accepted and a no-op
    writes_before = len(portal.writes())
    assert (
        await _call(hass, HoneywellService.SET_SCHEDULE, {"periods": periods}) is None
    )
    assert len(portal.writes()) == writes_before


async def test_set_schedule_dry_run_default_false_and_no_writes(
    hass: HomeAssistant, entry: MockConfigEntry, portal: FakePortal
) -> None:
    """dry_run returns the diff and posts nothing."""
    response = await _call(
        hass,
        HoneywellService.SET_SCHEDULE,
        {"periods": [{"day": "all", "period": "sleep", "heat": 22}], "dry_run": True},
        return_response=True,
    )
    data = response[ENTITY_ID]
    assert data["dry_run"] is True
    assert len(data["diff"]) == 7
    assert portal.writes() == []


@pytest.mark.parametrize(
    ("period", "key", "placeholders"),
    [
        (
            {"day": "mon", "period": "wake", "heat": 36},
            "schedule_invalid_temperature",
            {"min_temp": "20", "max_temp": "35"},
        ),
        (
            # Cool is checked against the cool range even in heat mode.
            {"day": "mon", "period": "wake", "cool": 25},
            "schedule_invalid_temperature",
            {"min_temp": "10.0", "max_temp": "20.0"},
        ),
        (
            {"day": "mon", "period": "wake", "start": "06:20:00"},
            "schedule_invalid_start",
            None,
        ),
    ],
)
async def test_set_schedule_validation(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    portal: FakePortal,
    period: dict,
    key: str,
    placeholders: dict | None,
) -> None:
    """Out-of-range temps (entity min/max) and off-quarter times are rejected."""
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, HoneywellService.SET_SCHEDULE, {"periods": [period]})
    assert err.value.translation_key == key
    if placeholders:
        for k, v in placeholders.items():
            assert err.value.translation_placeholders[k].startswith(v)
    assert portal.requests == []


@pytest.mark.parametrize(
    "periods",
    [
        [],
        [{"period": "wake", "heat": 20}],
        [{"day": "funday", "period": "wake", "heat": 20}],
        [{"day": "mon", "period": "nap", "heat": 20}],
        [{"day": "mon", "period": "wake", "heat": "hot"}],
        [{"day": "mon", "period": "wake", "start": "noon-ish"}],
        [{"day": "mon", "period": "wake", "heat": 20, "bogus": 1}],
    ],
)
async def test_set_schedule_schema_rejections(
    hass: HomeAssistant, entry: MockConfigEntry, portal: FakePortal, periods: list
) -> None:
    """Malformed action data is rejected by the schema."""
    with pytest.raises(probatio.Invalid):
        await _call(hass, HoneywellService.SET_SCHEDULE, {"periods": periods})
    assert portal.requests == []


async def test_set_schedule_failure_surfaces_as_error(
    hass: HomeAssistant, entry: MockConfigEntry, portal: FakePortal
) -> None:
    """A portal failure is raised as HomeAssistantError after a discard."""
    portal.fail_edit_number = 1
    with pytest.raises(HomeAssistantError) as err:
        await _call(
            hass,
            HoneywellService.SET_SCHEDULE,
            {"periods": [{"day": "mon", "period": "wake", "heat": 22}]},
        )
    assert err.value.translation_key == "schedule_write_failed"
    assert "DiscardChangesInSchedule" in portal.requests[-1].path


async def test_diagnostics_include_redacted_raw_schedule(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    entry: MockConfigEntry,
    portal: FakePortal,
) -> None:
    """After a read, diagnostics carry the last raw schedule response."""
    before = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert "Schedule (last raw response)" not in before["Device 1234567"]

    portal.committed[0]["DeviceID"] = 1234567
    await _call(hass, HoneywellService.GET_SCHEDULE, {}, return_response=True)
    after = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    raw = after["Device 1234567"]["Schedule (last raw response)"]
    assert raw["Schedule"]["SchedulePeriods"][0]["DeviceID"] == "**REDACTED**"
    assert raw["Schedule"]["SchedulePeriods"][0]["PeriodID"] == "0_0"
