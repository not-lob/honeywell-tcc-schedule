"""Tests for the editor-form parser, start-time formatting and round-trips."""

import pytest

from custom_components.honeywell.schedule import (
    FIELD_COOL,
    FIELD_HEAT,
    FIELD_START,
    ScheduleClient,
    apply_overrides,
    format_start_like,
    format_temperature_like,
    parse_form,
)
from homeassistant.exceptions import HomeAssistantError

from .fake_portal import FakePortal, make_client
from .schedule_fixtures import make_period, render_form


def test_parse_form_collects_everything_in_order() -> None:
    """Hidden, text, select, unchecked/duplicate checkbox and textarea fields."""
    fields = parse_form(render_form(make_period(2, 1)))
    assert fields == [
        ("__RequestVerificationToken", "tok&en=="),
        ("PeriodTemplate.Day", "2"),
        ("PeriodTemplate.PeriodType", "1"),
        ("PeriodTemplate.OrigStartTime", "08:00"),
        ("PeriodTemplate.StartTime", "08:00"),
        ("PeriodTemplate.OrigHeatSetpoint", "17.0"),
        ("PeriodTemplate.HeatSetpoint", "17.0"),
        ("PeriodTemplate.OrigCoolSetpoint", "27.0"),
        ("PeriodTemplate.CoolSetpoint", "27.0"),
        ("PeriodTemplate.FanMode", "Auto"),  # selected option, not the first
        ("PeriodTemplate.OrigFanMode", "Auto"),
        ("ScheduleFan", "false"),  # unchecked box skipped, hidden twin kept
        ("PeriodTemplate.Notes", "a & b"),
        # disabled input and submit button are not submitted
    ]


def test_parse_form_picks_the_period_form_and_checked_boxes() -> None:
    """With several forms the one holding PeriodTemplate fields wins."""
    html = """
    <form><input name="q" value="search"></form>
    <form>
      <input type="hidden" name="PeriodTemplate.StartTime" value="6:00 AM">
      <input type="checkbox" name="ScheduleFan" value="true" checked>
      <input type="radio" name="r" value="a"><input type="radio" name="r" value="b" checked>
      <select name="s"><option>first</option><option>second</option></select>
    </form>"""
    assert parse_form(html) == [
        ("PeriodTemplate.StartTime", "6:00 AM"),
        ("ScheduleFan", "true"),
        ("r", "b"),
        ("s", "first"),
    ]


def test_parse_form_without_form_tag_and_failure() -> None:
    """Loose inputs are used; a page without inputs is an error."""
    assert parse_form('<input name="PeriodTemplate.StartTime" value="1:00">') == [
        ("PeriodTemplate.StartTime", "1:00")
    ]
    with pytest.raises(HomeAssistantError) as err:
        parse_form("<html><body>nothing here</body></html>")
    assert err.value.translation_key == "schedule_form_unparseable"


def test_apply_overrides_only_touches_named_fields() -> None:
    """Everything else, including Orig* and hidden fields, is preserved."""
    fields = parse_form(render_form(make_period(0, 0)))
    out = apply_overrides(fields, {FIELD_START: "06:30", FIELD_HEAT: "21"})
    changed = {(a, b) for (a, b), (_, c) in zip(fields, out, strict=True) if b != c}
    assert changed == {(FIELD_START, "06:00"), (FIELD_HEAT, "20.0")}
    assert [n for n, _ in out] == [n for n, _ in fields]
    assert dict(out)["PeriodTemplate.OrigStartTime"] == "06:00"
    assert dict(out)["__RequestVerificationToken"] == "tok&en=="


def test_apply_overrides_unknown_field() -> None:
    """Overriding a field the form lacks fails loudly."""
    with pytest.raises(HomeAssistantError) as err:
        apply_overrides([("a", "1")], {"PeriodTemplate.StartTime": "x"})
    assert err.value.translation_key == "schedule_form_unparseable"


@pytest.mark.parametrize(
    ("original", "minutes", "expected"),
    [
        ("06:00", 390, "06:30"),  # 24h zero padded
        ("6:00", 390, "6:30"),  # 24h unpadded
        ("18:00", 1125, "18:45"),
        ("06:00:00", 390, "06:30:00"),  # seconds preserved
        ("00:00", 0, "00:00"),
        ("6:00 AM", 390, "6:30 AM"),
        ("6:00 AM", 18 * 60 + 15, "6:15 PM"),
        ("6:00 AM", 0, "12:00 AM"),
        ("6:00 AM", 12 * 60, "12:00 PM"),
        ("06:00 AM", 390, "06:30 AM"),  # padded 12h
        ("6:00 am", 18 * 60, "6:00 pm"),  # lower case marker
        ("6:00AM", 390, "6:30AM"),  # no space
        ("360", 390, "390"),  # minutes since midnight
    ],
)
def test_format_start_like(original: str, minutes: int, expected: str) -> None:
    """The new start time keeps the original textual format."""
    assert format_start_like(original, minutes) == expected


def test_format_start_like_unknown_style() -> None:
    """Unknown styles are refused rather than guessed."""
    with pytest.raises(ValueError, match="unrecognised"):
        format_start_like("six thirty", 390)


@pytest.mark.parametrize(
    ("original", "value", "expected"),
    [
        ("20.0", 21.0, "21.0"),
        ("20", 21.0, "21"),
        ("20.0", 21.5, "21.5"),
        (None, 21.0, "21"),
    ],
)
def test_format_temperature_like(original, value, expected) -> None:
    """Setpoints keep the original decimal style."""
    assert format_temperature_like(original, value) == expected


@pytest.mark.parametrize(
    ("style", "expected_start"),
    [("24h", "06:30"), ("12h", "6:30 AM"), ("12h_padded_lower", "06:30 am")],
)
async def test_edit_period_round_trip(style: str, expected_start: str) -> None:
    """The POST carries every form field verbatim except the changed ones."""
    portal = FakePortal(form_style=style)
    sc = ScheduleClient(make_client(portal), "1234567")
    original_fields = parse_form(render_form(portal.period("0_0"), style=style))

    await sc.edit_period("0_0", start_minutes=390, heat=21.5)

    [get, post] = portal.requests
    assert (get.method, post.method) == ("get", "post")
    assert get.query == "period=0_0"
    assert post.path == "/portal/Device/Menu/EditScheduledPeriod/1234567"
    assert post.headers["Content-Type"].startswith("application/x-www-form-urlencoded")
    sent = post.form
    assert [n for n, _ in sent] == [n for n, _ in original_fields]
    diffs = {
        n: v for (n, v), (_, o) in zip(sent, original_fields, strict=True) if v != o
    }
    assert diffs == {FIELD_START: expected_start, FIELD_HEAT: "21.5"}
    assert ("PeriodTemplate.OrigStartTime", original_fields[3][1]) in sent
    assert ("__RequestVerificationToken", "tok&en==") in sent
    assert ("ScheduleFan", "false") in sent
    assert dict(sent)[FIELD_COOL] == "25.0"


async def test_edit_period_does_not_mutate_client_headers() -> None:
    """The form content type is applied to a copy of the client's headers."""
    portal = FakePortal()
    client = make_client(portal)
    before = dict(client._headers)
    await ScheduleClient(client, "1234567").edit_period("0_0", cool=26.0)
    assert client._headers == before


async def test_edit_period_unknown_start_format_fails_before_posting() -> None:
    """If the form's start style is unrecognised nothing is posted."""
    portal = FakePortal()
    sc = ScheduleClient(make_client(portal), "1234567")
    weird = render_form(portal.period("0_0")).replace('value="06:00"', 'value="six"')
    real_handle = portal.handle

    async def handle(method, url, data, headers):
        resp = await real_handle(method, url, data, headers)
        if method == "get" and "EditScheduledPeriod" in url:
            resp._body = weird
        return resp

    portal.handle = handle
    with pytest.raises(HomeAssistantError) as err:
        await sc.edit_period("0_0", start_minutes=390)
    assert err.value.translation_key == "schedule_form_unparseable"
    assert [r.method for r in portal.requests] == ["get"]
