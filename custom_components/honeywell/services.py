"""Services for the Honeywell integration."""

from enum import StrEnum

import probatio

from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN
from homeassistant.core import HomeAssistant, SupportsResponse, callback
from homeassistant.helpers import config_validation as cv, service

from .const import DOMAIN
from .schedule import DAY_CHOICES, PERIOD_NAMES


class HoneywellService(StrEnum):
    """Store keys for Honeywell services."""

    GET_SCHEDULE = "get_schedule"
    SET_HOLD_UNTIL = "set_hold_until"
    SET_SCHEDULE = "set_schedule"


class HoneywellServiceArgument(StrEnum):
    """Store keys for Honeywell service arguments."""

    COOL = "cool"
    DAY = "day"
    DRY_RUN = "dry_run"
    HEAT = "heat"
    PERIOD = "period"
    PERIODS = "periods"
    START = "start"
    TEMPERATURE = "temperature"
    UNTIL = "until"


SCHEDULE_PERIOD_SCHEMA = probatio.Schema(
    {
        probatio.Required(HoneywellServiceArgument.DAY): probatio.In(DAY_CHOICES),
        probatio.Required(HoneywellServiceArgument.PERIOD): probatio.In(PERIOD_NAMES),
        probatio.Optional(HoneywellServiceArgument.START): cv.time,
        probatio.Optional(HoneywellServiceArgument.HEAT): probatio.Coerce(float),
        probatio.Optional(HoneywellServiceArgument.COOL): probatio.Coerce(float),
    }
)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Set up the services for the Honeywell integration."""
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        HoneywellService.SET_HOLD_UNTIL,
        entity_domain=CLIMATE_DOMAIN,
        schema={
            probatio.Required(HoneywellServiceArgument.UNTIL): cv.time,
            probatio.Optional(HoneywellServiceArgument.TEMPERATURE): probatio.Coerce(
                float
            ),
        },
        func="async_set_hold_until",
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        HoneywellService.GET_SCHEDULE,
        entity_domain=CLIMATE_DOMAIN,
        schema=None,
        func="async_get_schedule",
        supports_response=SupportsResponse.ONLY,
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        HoneywellService.SET_SCHEDULE,
        entity_domain=CLIMATE_DOMAIN,
        schema={
            probatio.Required(HoneywellServiceArgument.PERIODS): probatio.All(
                [SCHEDULE_PERIOD_SCHEMA], probatio.Length(min=1)
            ),
            probatio.Optional(
                HoneywellServiceArgument.DRY_RUN, default=False
            ): cv.boolean,
        },
        func="async_set_schedule",
        supports_response=SupportsResponse.OPTIONAL,
    )
