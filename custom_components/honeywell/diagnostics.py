"""Diagnostics support for Honeywell."""

from typing import Any

from homeassistant.core import HomeAssistant

from . import HoneywellConfigEntry
from .schedule import get_last_raw, redact_raw


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    config_entry: HoneywellConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    honeywell = config_entry.runtime_data

    result: dict[str, Any] = {
        f"Device {device}": {
            "UI Data": module.raw_ui_data,
            "Fan Data": module.raw_fan_data,
            "DR Data": module.raw_dr_data,
        }
        for device, module in honeywell.devices.items()
    }
    for device in honeywell.devices:
        last_raw = get_last_raw(hass, device)
        if last_raw is not None:
            result[f"Device {device}"]["Schedule (last raw response)"] = redact_raw(
                last_raw, [device]
            )
    return result
