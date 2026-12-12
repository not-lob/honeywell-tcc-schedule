# Honeywell TCC with schedules

A copy of Home Assistant core's `honeywell` integration (tag 2026.12.0) with two
extra actions that read and edit the weekly program stored on the thermostat.
Same domain (`honeywell`), so it overrides the built-in integration and keeps
your existing config entry and entities. Climate, humidifier, sensor and switch
behaviour are unchanged.

**Status:** the schedule endpoints of the Total Connect Comfort portal are
undocumented. Verified live on one thermostat (2026-12-12, °C, 4 periods/day):
reading the schedule, editing a period, sending it to the thermostat, day index 0 =
Monday, `IsCancelled` marking a turned-off period, and the editor form's 24-hour
`HH:MM:SS` start time. Honeywell can change these endpoints without notice.

## Install

1. Copy `custom_components/honeywell` to `/config/custom_components/honeywell`
   (or add this repo to HACS as a custom repository).
2. Restart Home Assistant. The existing Honeywell entry loads from the custom
   copy; check the climate entity still works.

## Actions

Both are entity actions on `climate` entities of this integration. Temperatures
are in the thermostat's own unit (the response says which). Day index 0 is Monday (confirmed against the Honeywell app on a real
thermostat); responses include `day_order` and the raw day index.

### `honeywell.get_schedule` (response only)

```yaml
action: honeywell.get_schedule
target:
  entity_id: climate.thermostat
response_variable: sched
```

Returns `periods` (`period_id`, `day`, `day_name`, `period`, `start` "HH:MM",
`heat`, `cool`, `fan`, `enabled`), `temperature_unit`, `day_order` and the
`raw` portal JSON.

### `honeywell.set_schedule` (response optional)

```yaml
action: honeywell.set_schedule
target:
  entity_id: climate.thermostat
data:
  dry_run: true            # report the diff, write nothing
  periods:
    - day: weekdays        # mon..sun, weekdays, weekends, all
      period: wake         # wake, leave, return, sleep
      start: "06:30:00"    # optional, must be a quarter hour
      heat: 20             # optional
      cool: 25             # optional
response_variable: result
```

Start times must be on a quarter hour and temperatures within the thermostat's
own heat and cool setpoint limits (each checked separately, whatever the mode). Only periods that actually differ are edited, the changes are
committed once, and on any failure pending edits are discarded and an error is
raised. The response contains `diff` and the re-read `schedule`.

## First run

1. `get_schedule`: compare `raw` and the day order with the Honeywell app; fix
   `DAY_ORDER` / the parser in `schedule.py` if they differ.
2. `set_schedule` with `dry_run: true`.
3. One small real edit you approve, then verify on the thermostat and restore
   if needed. Debug logging for `custom_components.honeywell.schedule` shows
   raw responses (credentials and form tokens are never logged). Diagnostics
   include the last raw schedule response with identifiers redacted.

## Rollback

Delete `/config/custom_components/honeywell` and restart. The built-in
integration takes over unchanged.

## Re-sync with core on HA upgrades

This copy freezes core's code at 2026.12.0 and will not receive core fixes.
After each Home Assistant upgrade, diff `homeassistant/components/honeywell` in
the new release against this folder, port changes (the only local differences
are `schedule.py`, the schedule parts of `climate.py`, `services.py`,
`services.yaml`, `strings.json`, `icons.json`, `diagnostics.py`,
`translations/en.json` and the manifest `version`), then bump `version` and
`hacs.json`. Remove this folder if core ever ships schedule support.

## Tests

Needs Python 3.14, `homeassistant==2026.12.0`, `AIOSomecomfort==0.0.38` and
`pytest-homeassistant-custom-component`; run `pytest` from the repo root. No
release of that plugin matches HA 2026.12.0 yet (latest, 0.13.375, pins
2026.10.4), so the suite was run with 0.13.375 plus two local workarounds: a
`respx` alias for `respx2`, and importing `_clear_logger_overwrites` from
`homeassistant.components.logger.helpers`.


## License

Apache License 2.0. Most of `custom_components/honeywell` is copied from Home
Assistant core (Copyright Home Assistant contributors, Apache-2.0); the schedule
support (`schedule.py` and the related changes) is new.
