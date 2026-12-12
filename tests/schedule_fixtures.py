"""Sample portal payloads for the schedule tests.

IMPORTANT: every payload in this file is ASSUMED, NOT OBSERVED. The real
GetScheduleData JSON and the real EditScheduledPeriod form have never been seen
by the author (Honeywell's portal was unreachable while writing this). The
shapes below are plausible guesses derived from field names mentioned in the
plan; they exist to exercise the defensive parser, not to document the API.
"""

from html import escape
from typing import Any

from custom_components.honeywell.schedule import parse_start_time

# Default weekly program: wake / leave / return / sleep
DEFAULT_TIMES = [(6, 0), (8, 0), (18, 0), (22, 0)]
DEFAULT_HEAT = [20.0, 17.0, 21.0, 18.0]
DEFAULT_COOL = [25.0, 27.0, 25.0, 26.0]

START_SHAPES = ("hours_minutes", "string_24h", "string_12h", "minutes_int")


def start_value(hours: int, minutes: int, shape: str) -> Any:
    """Return a StartTime value in one of the assumed shapes."""
    if shape == "hours_minutes":
        return {"Hours": hours, "Minutes": minutes}
    if shape == "string_24h":
        return f"{hours:02d}:{minutes:02d}"
    if shape == "string_12h":
        return f"{hours % 12 or 12}:{minutes:02d} {'AM' if hours < 12 else 'PM'}"
    if shape == "minutes_int":
        return hours * 60 + minutes
    raise ValueError(shape)


def make_period(
    day: int,
    ptype: int,
    *,
    start_shape: str = "hours_minutes",
    temps_as_strings: bool = False,
    times: list[tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Build one assumed SchedulePeriods entry."""
    hours, minutes = (times or DEFAULT_TIMES)[ptype]
    heat, cool = DEFAULT_HEAT[ptype], DEFAULT_COOL[ptype]
    return {
        "PeriodID": f"{day}_{ptype}",
        "Day": day,
        "PeriodType": ptype,
        "StartTime": start_value(hours, minutes, start_shape),
        "HeatSetpoint": str(heat) if temps_as_strings else heat,
        "CoolSetpoint": str(cool) if temps_as_strings else cool,
        "FanMode": "Auto",
        "ScheduleFan": False,
        "IsCancelled": False,
    }


def make_schedule(**kwargs: Any) -> list[dict[str, Any]]:
    """Return 28 assumed periods (7 days x 4)."""
    return [make_period(d, t, **kwargs) for d in range(7) for t in range(4)]


def wrap(periods: list[dict[str, Any]]) -> dict[str, Any]:
    """Wrap periods the way the plan says GetScheduleData does (assumed)."""
    return {"Schedule": {"SchedulePeriods": periods, "Extra": {"Anything": 1}}}


def render_form(
    period: dict[str, Any], *, style: str = "24h", token: str = "tok&en=="
) -> str:
    """Render an ASSUMED EditScheduledPeriod form (hidden/orig fields included)."""
    minutes = parse_start_time(period["StartTime"])
    hours, mins = divmod(minutes, 60)
    if style == "12h":
        text = f"{hours % 12 or 12}:{mins:02d} {'AM' if hours < 12 else 'PM'}"
    elif style == "12h_padded_lower":
        text = f"{hours % 12 or 12:02d}:{mins:02d} {'am' if hours < 12 else 'pm'}"
    else:
        text = f"{hours:02d}:{mins:02d}"
    heat = f"{period['HeatSetpoint']}"
    cool = f"{period['CoolSetpoint']}"
    return f"""<html><body>
<div class="title">Edit period</div>
<form action="/portal/Device/Menu/EditScheduledPeriod/1234567" method="post">
<input name="__RequestVerificationToken" type="hidden" value="{escape(token)}" />
<input name="PeriodTemplate.Day" type="hidden" value="{period["Day"]}" />
<input name="PeriodTemplate.PeriodType" type="hidden" value="{period["PeriodType"]}" />
<input name="PeriodTemplate.OrigStartTime" type="hidden" value="{text}" />
<input id="st" name="PeriodTemplate.StartTime" type="text" value="{text}" />
<input name="PeriodTemplate.OrigHeatSetpoint" type="hidden" value="{heat}">
<input name="PeriodTemplate.HeatSetpoint" type="text" value="{heat}">
<input name="PeriodTemplate.OrigCoolSetpoint" type="hidden" value="{cool}">
<input name="PeriodTemplate.CoolSetpoint" type="text" value="{cool}">
<select name="PeriodTemplate.FanMode">
  <option value="On">On</option>
  <option value="Auto" selected="selected">Auto</option>
</select>
<input name="PeriodTemplate.OrigFanMode" type="hidden" value="Auto" />
<input type="checkbox" name="ScheduleFan" value="true" />
<input type="hidden" name="ScheduleFan" value="false" />
<textarea name="PeriodTemplate.Notes">a &amp; b</textarea>
<input type="text" name="disabledField" value="x" disabled />
<input type="submit" name="save" value="Save" />
</form>
</body></html>"""


LOGIN_PAGE = """<html><body><form action="/portal" method="post">
<input name="UserName" type="text" /><input name="Password" type="password" />
</form></body></html>"""
