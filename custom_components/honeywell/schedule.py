"""Weekly schedule support for Honeywell Total Connect Comfort (US).

This talks to the undocumented web-portal endpoints that the TCC website uses
to show and edit the thermostat's weekly program. None of the response shapes
handled here have been observed against a live portal; everything is parsed
defensively, the raw payloads are always returned/logged at debug level, and
the form editor is round-tripped instead of being rebuilt from scratch.

The portal session (cookies, headers, timeout, login) is borrowed from the
``aiosomecomfort`` client the integration already owns. No credentials are
ever logged from here.
"""

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field
from html.parser import HTMLParser
import json
import logging
import re
from typing import Any
from urllib.parse import quote, urlencode
import weakref

import aiohttp
import aiosomecomfort
from aiosomecomfort import AIOSomeComfort

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Day index 0 is NOT verified. Edit this tuple if a live response shows that
# index 0 is Sunday (e.g. ("sun", "mon", ...)); everything else follows.
# Day index 0 is Monday: confirmed live against the Honeywell app (2026-12-12).
DAY_ORDER: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WEEKDAYS: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri")
WEEKENDS: tuple[str, ...] = ("sat", "sun")
DAY_CHOICES: tuple[str, ...] = (*DAY_ORDER, "weekdays", "weekends", "all")

# PeriodType 0-3 -> name. Unverified beyond the plan's assumption.
PERIOD_NAMES: tuple[str, ...] = ("wake", "leave", "return", "sleep")

FIELD_START = "PeriodTemplate.StartTime"
FIELD_HEAT = "PeriodTemplate.HeatSetpoint"
FIELD_COOL = "PeriodTemplate.CoolSetpoint"

# Keys whose values are identifiers worth hiding in diagnostics.
_ID_KEYS = {
    "deviceid",
    "locationid",
    "macid",
    "gatewayid",
    "userid",
    "username",
    "email",
    "serialnumber",
}
REDACTED = "**REDACTED**"
_SECRET_FIELD_RE = re.compile(r"token|verification|password|secret", re.IGNORECASE)
_TOKEN_VALUE_RE = re.compile(
    r"""(name\s*=\s*["'][^"']*(?:token|verification)[^"']*["'][^>]*value\s*=\s*["'])[^"']*""",
    re.IGNORECASE,
)

_locks: weakref.WeakKeyDictionary[Any, asyncio.Lock] = weakref.WeakKeyDictionary()


def _lock_for(client: AIOSomeComfort) -> asyncio.Lock:
    """Return the lock serialising schedule work on one portal session.

    DiscardChangesInSchedule carries no device id, so pending edits are
    session-wide; operations must not interleave.
    """
    lock = _locks.get(client)
    if lock is None:
        lock = _locks[client] = asyncio.Lock()
    return lock


def _error(key: str, **placeholders: str) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders or None,
    )


def _validation_error(key: str, **placeholders: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders or None,
    )


# ---------------------------------------------------------------------------
# Value parsing / formatting helpers (pure functions)
# ---------------------------------------------------------------------------

_TIME_RE = re.compile(
    r"^\s*(\d{1,2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?\s*(?:([AaPp][Mm]))?\s*$"
)


def _to_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def parse_start_time(value: Any) -> int | None:
    """Return minutes since midnight for the shapes a StartTime may take.

    Accepted: {"Hours": h, "Minutes": m} (any key case), "06:30", "6:30 AM",
    "06:30:00", minutes-since-midnight as int or digit string. Anything else
    gives None.
    """
    if isinstance(value, dict):
        lowered = {str(k).lower(): v for k, v in value.items()}
        hours = _to_int(lowered.get("hours", lowered.get("hour")))
        minutes = _to_int(lowered.get("minutes", lowered.get("minute", 0)))
        if hours is None or minutes is None:
            return None
        total = hours * 60 + minutes
        return total if 0 <= total <= 1440 else None
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        number = _to_int(value)
        return number if number is not None and 0 <= number <= 1440 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            number = int(text)
            return number if number <= 1440 else None
        match = _TIME_RE.match(text)
        if not match:
            return None
        hours, minutes = int(match.group(1)), int(match.group(2))
        marker = match.group(4)
        if marker:
            if not 1 <= hours <= 12:
                return None
            hours = hours % 12 + (12 if marker.lower() == "pm" else 0)
        if hours > 24 or minutes > 59:
            return None
        return hours * 60 + minutes
    return None


def format_hhmm(minutes: int | None) -> str | None:
    """Return minutes since midnight as HH:MM."""
    if minutes is None:
        return None
    return f"{minutes // 60 % 24:02d}:{minutes % 60:02d}"


def parse_temperature(value: Any) -> float | None:
    """Parse a setpoint that may be a number or a numeric string."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def format_start_like(original: str, minutes: int) -> str:
    """Render minutes in the same textual style as the form's original value.

    Supports 24h ("06:30", "6:30", "06:30:00"), 12h ("6:30 AM", "06:30pm")
    and plain minutes ("390"). Unknown styles raise ValueError.
    """
    text = original.strip()
    if text.isdigit():
        return str(minutes)
    match = _TIME_RE.match(text)
    if not match:
        raise ValueError("unrecognised start time format")
    hour_text, seconds, marker = match.group(1), match.group(3), match.group(4)
    suffix = ":00" if seconds is not None else ""
    hours, mins = minutes // 60 % 24, minutes % 60
    if marker:
        hour12 = hours % 12 or 12
        padded = len(hour_text) == 2 and hour_text.startswith("0")
        hour_str = f"{hour12:02d}" if padded else str(hour12)
        spacer = re.search(r"\d(\s*)[AaPp][Mm]\s*$", text).group(1)  # type: ignore[union-attr]
        am_pm = "AM" if hours < 12 else "PM"
        if marker.islower():
            am_pm = am_pm.lower()
        return f"{hour_str}:{mins:02d}{suffix}{spacer}{am_pm}"
    hour_str = str(hours) if len(hour_text) == 1 else f"{hours:02d}"
    return f"{hour_str}:{mins:02d}{suffix}"


def format_temperature_like(original: str | None, value: float) -> str:
    """Render a setpoint in the style of the form's original value."""
    if value.is_integer():
        if original is not None and "." in original:
            return f"{value:.1f}"
        return str(int(value))
    return format(value, "g")


def expand_days(spec: str) -> list[int]:
    """Expand a day selector to indices into DAY_ORDER."""
    if spec == "weekdays":
        names: Iterable[str] = WEEKDAYS
    elif spec == "weekends":
        names = WEEKENDS
    elif spec == "all":
        names = DAY_ORDER
    elif spec in DAY_ORDER:
        names = (spec,)
    else:
        raise _validation_error("schedule_invalid_day", day=str(spec))
    return [DAY_ORDER.index(name) for name in names]


def _day_index(value: Any) -> int | None:
    number = _to_int(value)
    if number is not None:
        return number if 0 <= number < len(DAY_ORDER) else None
    if isinstance(value, str):
        short = value.strip().lower()[:3]
        if short in DAY_ORDER:
            return DAY_ORDER.index(short)
    return None


def _period_index(value: Any) -> int | None:
    number = _to_int(value)
    if number is not None:
        return number if 0 <= number < len(PERIOD_NAMES) else None
    if isinstance(value, str):
        name = value.strip().lower()
        if name in PERIOD_NAMES:
            return PERIOD_NAMES.index(name)
    return None


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


_DISABLED_FLAGS = ("iscancelled", "cancelled", "isdisabled", "disabled", "isunused")
_ENABLED_FLAGS = ("isenabled", "enabled")


# ---------------------------------------------------------------------------
# Normalised schedule
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SchedulePeriod:
    """One normalised schedule period."""

    period_id: str
    day: int | None
    period: str | None
    start_minutes: int | None
    heat: float | None
    cool: float | None
    fan: str | None
    enabled: bool

    @property
    def day_name(self) -> str | None:
        """Best-guess day name (see DAY_ORDER)."""
        if self.day is None or not 0 <= self.day < len(DAY_ORDER):
            return None
        return DAY_ORDER[self.day]

    def as_dict(self) -> dict[str, Any]:
        """Return the JSON-friendly representation."""
        return {
            "period_id": self.period_id,
            "day": self.day,
            "day_name": self.day_name,
            "period": self.period,
            "start": format_hhmm(self.start_minutes),
            "heat": self.heat,
            "cool": self.cool,
            "fan": self.fan,
            "enabled": self.enabled,
        }


@dataclass
class ScheduleData:
    """A normalised schedule plus the raw JSON it was built from."""

    periods: list[SchedulePeriod]
    raw: Any = field(repr=False)

    def as_dict(self, temperature_unit: str | None = None) -> dict[str, Any]:
        """Return the service-response representation."""
        return {
            "temperature_unit": temperature_unit,
            "day_order": list(DAY_ORDER),
            "periods": [p.as_dict() for p in self.periods],
            "raw": self.raw,
        }


def _period_list(raw: Any) -> list[Any] | None:
    if not isinstance(raw, dict):
        return None
    schedule = raw.get("Schedule", raw)
    if isinstance(schedule, dict):
        periods = schedule.get("SchedulePeriods")
        if isinstance(periods, list):
            return periods
    return None


def normalize_schedule(raw: Any) -> list[SchedulePeriod]:
    """Normalise a GetScheduleData payload; tolerate missing/odd keys."""
    items = _period_list(raw)
    if items is None:
        raise _error("schedule_unparseable")
    periods: list[SchedulePeriod] = []
    for item in items:
        if not isinstance(item, dict):
            _LOGGER.debug("Skipping non-dict schedule period: %r", item)
            continue
        pid = item.get("PeriodID")
        pid_day, _, pid_type = (
            str(pid).partition("_") if pid is not None else ("", "", "")
        )
        day = _day_index(item.get("Day", pid_day or None))
        ptype = _period_index(item.get("PeriodType", pid_type or None))
        if pid is None:
            if day is None or ptype is None:
                _LOGGER.debug("Skipping schedule period without id: %r", item)
                continue
            pid = f"{day}_{ptype}"
        lowered = {str(k).lower(): v for k, v in item.items()}
        enabled = not any(_truthy(lowered.get(k)) for k in _DISABLED_FLAGS)
        for key in _ENABLED_FLAGS:
            if key in lowered and not _truthy(lowered[key]):
                enabled = False
        fan = item.get("FanMode")
        periods.append(
            SchedulePeriod(
                period_id=str(pid),
                day=day,
                period=PERIOD_NAMES[ptype] if ptype is not None else None,
                start_minutes=parse_start_time(item.get("StartTime")),
                heat=parse_temperature(item.get("HeatSetpoint")),
                cool=parse_temperature(item.get("CoolSetpoint")),
                fan=None if fan is None else str(fan),
                enabled=enabled,
            )
        )
    periods.sort(
        key=lambda p: (
            p.day if p.day is not None else 99,
            _period_index(p.period) if p.period else 99,
        )
    )
    return periods


def redact_raw(raw: Any, secrets: Iterable[str] = ()) -> Any:
    """Return a copy of a raw portal payload with identifiers removed."""
    secret_list = [str(s) for s in secrets if s]

    def _walk(node: Any) -> Any:
        if isinstance(node, dict):
            return {
                k: REDACTED if str(k).lower() in _ID_KEYS else _walk(v)
                for k, v in node.items()
            }
        if isinstance(node, list):
            return [_walk(v) for v in node]
        if isinstance(node, int) and not isinstance(node, bool):
            return REDACTED if str(node) in secret_list else node
        if isinstance(node, str):
            for secret in secret_list:
                node = node.replace(secret, REDACTED)
        return node

    return _walk(raw)


# ---------------------------------------------------------------------------
# Edit form parsing
# ---------------------------------------------------------------------------

FormFields = list[tuple[str, str]]


class _FormParser(HTMLParser):
    """Collect successful-control name/value pairs per <form> (stdlib only)."""

    _SKIP_TYPES = {"submit", "button", "image", "reset", "file"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[FormFields] = []
        self.loose: FormFields = []
        self._current: FormFields | None = None
        self._select: dict[str, Any] | None = None
        self._option: dict[str, Any] | None = None
        self._textarea: dict[str, Any] | None = None

    def _target(self) -> FormFields:
        return self._current if self._current is not None else self.loose

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): ("" if v is None else v) for k, v in attrs}
        if tag == "form":
            self._current = []
            self.forms.append(self._current)
        elif tag == "input":
            name = a.get("name")
            kind = a.get("type", "text").lower()
            if not name or "disabled" in a or kind in self._SKIP_TYPES:
                return
            if kind in ("checkbox", "radio"):
                if "checked" in a:
                    self._target().append((name, a.get("value", "on")))
                return
            self._target().append((name, a.get("value", "")))
        elif tag == "select":
            self._select = {
                "name": a.get("name"),
                "disabled": "disabled" in a,
                "options": [],
                "target": self._target(),
            }
        elif tag == "option" and self._select is not None:
            self._option = {
                "value": a.get("value"),
                "selected": "selected" in a,
                "text": "",
            }
            self._select["options"].append(self._option)
        elif tag == "textarea":
            self._textarea = {
                "name": a.get("name"),
                "disabled": "disabled" in a,
                "text": "",
                "target": self._target(),
            }

    def handle_data(self, data: str) -> None:
        if self._option is not None:
            self._option["text"] += data
        elif self._textarea is not None:
            self._textarea["text"] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._current = None
        elif tag == "option":
            self._option = None
        elif tag == "select" and self._select is not None:
            select, self._select = self._select, None
            if not select["name"] or select["disabled"] or not select["options"]:
                return
            chosen = next((o for o in select["options"] if o["selected"]), None)
            if chosen is None:
                chosen = select["options"][0]
            value = chosen["value"]
            if value is None:
                value = chosen["text"].strip()
            select["target"].append((select["name"], value))
        elif tag == "textarea" and self._textarea is not None:
            area, self._textarea = self._textarea, None
            if area["name"] and not area["disabled"]:
                area["target"].append((area["name"], area["text"]))


def parse_form(html: str) -> FormFields:
    """Return the editor form's fields, in document order, duplicates kept."""
    parser = _FormParser()
    parser.feed(html)
    parser.close()
    for form in parser.forms:
        if any(name.startswith("PeriodTemplate.") for name, _ in form):
            return form
    if len(parser.forms) == 1 and parser.forms[0]:
        return parser.forms[0]
    if not parser.forms and parser.loose:
        return parser.loose
    raise _error("schedule_form_unparseable", detail="no period form found")


def apply_overrides(fields: FormFields, overrides: dict[str, str]) -> FormFields:
    """Return fields with only the overridden names replaced."""
    names = {name for name, _ in fields}
    missing = [name for name in overrides if name not in names]
    if missing:
        raise _error(
            "schedule_form_unparseable",
            detail=f"form has no field {missing[0]} (fields: {', '.join(sorted(names))})",
        )
    return [(name, overrides.get(name, value)) for name, value in fields]


def _redact_fields(fields: FormFields) -> FormFields:
    return [
        (name, REDACTED if _SECRET_FIELD_RE.search(name) else value)
        for name, value in fields
    ]


# ---------------------------------------------------------------------------
# Portal I/O
# ---------------------------------------------------------------------------


@dataclass
class _Response:
    status: int
    content_type: str
    text: str
    url_path: str


_USERNAME_RE = re.compile(r"""name\s*=\s*["']UserName["']""", re.IGNORECASE)
_PASSWORD_RE = re.compile(r"""name\s*=\s*["']Password["']""", re.IGNORECASE)


def _looks_like_login(text: str) -> bool:
    return bool(_USERNAME_RE.search(text) and _PASSWORD_RE.search(text))


def _auth_expired(resp: _Response) -> bool:
    if resp.status in (401, 403):
        return True
    if "/logon" in resp.url_path.lower() or "/login" in resp.url_path.lower():
        return True
    return resp.content_type == "text/html" and _looks_like_login(resp.text)


class ScheduleClient:
    """Thin portal wrapper reusing the aiosomecomfort session."""

    def __init__(self, client: AIOSomeComfort, device_id: str) -> None:
        """Initialise with the integration's client and a device id."""
        self._client = client
        self._device_id = str(device_id)

    @property
    def _base(self) -> str:
        return self._client._baseurl  # noqa: SLF001

    async def _send(
        self, method: str, path: str, body: str | None, form: bool
    ) -> _Response:
        client = self._client
        # Copy: the client mutates its own header dict on login.
        headers = dict(client._headers)  # noqa: SLF001
        if form:
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        kwargs: dict[str, Any] = {
            "headers": headers,
            "timeout": client._timeout,  # noqa: SLF001
        }
        if body is not None:
            kwargs["data"] = body
        resp = await getattr(client._session, method)(  # noqa: SLF001
            f"{self._base}{path}", **kwargs
        )
        client._update_auth_cookie(resp)  # noqa: SLF001
        text = await resp.text()
        return _Response(
            status=resp.status,
            content_type=resp.content_type,
            text=text,
            url_path=resp.url.path,
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        fields: FormFields | None = None,
    ) -> _Response:
        """Send one request; on session expiry log in once and retry once."""
        body = urlencode(fields) if fields is not None else None
        short = path.split("?", maxsplit=1)[0]
        for attempt in (1, 2):
            try:
                resp = await self._send(method, path, body, fields is not None)
            except (aiohttp.ClientError, TimeoutError) as err:
                raise _error(
                    "schedule_request_failed", detail=type(err).__name__
                ) from err
            if _auth_expired(resp):
                if attempt == 2:
                    raise _error("schedule_auth_failed")
                _LOGGER.debug(
                    "Honeywell session expired at %s; logging in again", short
                )
                try:
                    await self._client.login()
                except aiosomecomfort.SomeComfortError as err:
                    raise _error("schedule_auth_failed") from err
                except (aiohttp.ClientError, TimeoutError) as err:
                    raise _error(
                        "schedule_request_failed", detail=type(err).__name__
                    ) from err
                continue
            if resp.status >= 500:
                raise _error("schedule_request_failed", detail=f"HTTP {resp.status}")
            if resp.status != 200:
                raise _error("schedule_request_failed", detail=f"HTTP {resp.status}")
            return resp
        raise _error("schedule_auth_failed")  # pragma: no cover

    async def get_schedule(self) -> ScheduleData:
        """Read and normalise the schedule."""
        resp = await self._request(
            "post", f"/portal/Device/Menu/GetScheduleData/{self._device_id}"
        )
        _LOGGER.debug("GetScheduleData raw response: %s", resp.text)
        try:
            raw = json.loads(resp.text)
        except ValueError as err:
            raise _error("schedule_unparseable") from err
        return ScheduleData(periods=normalize_schedule(raw), raw=raw)

    async def get_period_form(self, period_id: str) -> FormFields:
        """Fetch and parse the editor form for one period."""
        resp = await self._request(
            "get",
            f"/portal/Device/Menu/EditScheduledPeriod/{self._device_id}"
            f"?period={quote(period_id, safe='')}",
        )
        try:
            fields = parse_form(resp.text)
        except HomeAssistantError:
            _LOGGER.debug(
                "Unparseable edit form for %s: %s",
                period_id,
                _TOKEN_VALUE_RE.sub(r"\1" + REDACTED, resp.text)[:4000],
            )
            raise
        _LOGGER.debug("Edit form fields for %s: %s", period_id, _redact_fields(fields))
        return fields

    async def edit_period(
        self,
        period_id: str,
        *,
        start_minutes: int | None = None,
        heat: float | None = None,
        cool: float | None = None,
    ) -> None:
        """Round-trip the period's form, overriding only what changed."""
        fields = await self.get_period_form(period_id)
        current = dict(fields)
        overrides: dict[str, str] = {}
        if start_minutes is not None:
            try:
                overrides[FIELD_START] = format_start_like(
                    current.get(FIELD_START, ""), start_minutes
                )
            except ValueError as err:
                raise _error(
                    "schedule_form_unparseable",
                    detail=f"{err}: {current.get(FIELD_START, '')!r}",
                ) from err
        if heat is not None:
            overrides[FIELD_HEAT] = format_temperature_like(
                current.get(FIELD_HEAT), heat
            )
        if cool is not None:
            overrides[FIELD_COOL] = format_temperature_like(
                current.get(FIELD_COOL), cool
            )
        payload = apply_overrides(fields, overrides)
        _LOGGER.debug("Posting edit for %s: %s", period_id, _redact_fields(payload))
        resp = await self._request(
            "post",
            f"/portal/Device/Menu/EditScheduledPeriod/{self._device_id}",
            fields=payload,
        )
        _LOGGER.debug("EditScheduledPeriod response: %s", resp.text[:2000])
        _check_json_success(resp)

    async def send(self) -> None:
        """Commit pending edits to the thermostat."""
        resp = await self._request(
            "post", f"/portal/Device/Menu/SendSchedule?deviceId={self._device_id}"
        )
        _LOGGER.debug("SendSchedule response: %s", resp.text[:2000])
        _check_json_success(resp)

    async def discard(self) -> None:
        """Throw away pending edits."""
        resp = await self._request(
            "post", "/portal/Device/Menu/DiscardChangesInSchedule"
        )
        _LOGGER.debug("DiscardChangesInSchedule response: %s", resp.text[:2000])


def _check_json_success(resp: _Response) -> None:
    """If the portal answered JSON with an explicit failure flag, raise."""
    if resp.content_type != "application/json":
        return
    try:
        data = json.loads(resp.text)
    except ValueError:
        return
    if isinstance(data, dict):
        for key in ("success", "Success"):
            if key in data and data[key] in (False, 0, "false", "False"):
                raise _error(
                    "schedule_request_failed", detail="portal reported failure"
                )


# ---------------------------------------------------------------------------
# Diffing and the high-level operations
# ---------------------------------------------------------------------------


@dataclass
class PeriodChange:
    """The requested changes for one existing period (only differing fields)."""

    period: SchedulePeriod
    start_minutes: int | None = None
    heat: float | None = None
    cool: float | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return the JSON-friendly diff entry."""
        p = self.period
        changes: dict[str, Any] = {}
        if self.start_minutes is not None:
            changes["start"] = {
                "from": format_hhmm(p.start_minutes),
                "to": format_hhmm(self.start_minutes),
            }
        if self.heat is not None:
            changes["heat"] = {"from": p.heat, "to": self.heat}
        if self.cool is not None:
            changes["cool"] = {"from": p.cool, "to": self.cool}
        return {
            "period_id": p.period_id,
            "day": p.day,
            "day_name": p.day_name,
            "period": p.period,
            "changes": changes,
        }


def _differs(current: float | None, wanted: float) -> bool:
    return current is None or abs(current - wanted) > 0.001


def compute_diff(
    current: list[SchedulePeriod], entries: list[dict[str, Any]]
) -> list[PeriodChange]:
    """Expand the requested entries and keep only fields that really change.

    Entries are ``{day, period, start?: minutes, heat?, cool?}``. When several
    entries hit the same day/period, later fields override earlier ones.
    """
    merged: dict[tuple[int, str], dict[str, Any]] = {}
    for entry in entries:
        for day in expand_days(entry["day"]):
            target = merged.setdefault((day, entry["period"]), {})
            for key in ("start", "heat", "cool"):
                if entry.get(key) is not None:
                    target[key] = entry[key]

    by_slot = {(p.day, p.period): p for p in current}
    changes: list[PeriodChange] = []
    for (day, name), wanted in merged.items():
        period = by_slot.get((day, name))
        if period is None:
            raise _validation_error(
                "schedule_period_not_found", day=DAY_ORDER[day], period=name
            )
        change = PeriodChange(period)
        if "start" in wanted and wanted["start"] != period.start_minutes:
            change.start_minutes = wanted["start"]
        if "heat" in wanted and _differs(period.heat, wanted["heat"]):
            change.heat = wanted["heat"]
        if "cool" in wanted and _differs(period.cool, wanted["cool"]):
            change.cool = wanted["cool"]
        if (change.start_minutes, change.heat, change.cool) != (None, None, None):
            changes.append(change)
    return changes


Limits = dict[str, tuple[float, float]]


def validate_entries(
    entries: list[dict[str, Any]], limits: Limits
) -> list[dict[str, Any]]:
    """Validate service input and convert start times to minutes.

    ``limits`` maps "heat" and "cool" to that setpoint's own (min, max), so a
    value is checked against the right range whatever mode the system is in.
    """
    result: list[dict[str, Any]] = []
    for entry in entries:
        out: dict[str, Any] = {"day": entry["day"], "period": entry["period"]}
        start = entry.get("start")
        if start is not None:
            if start.minute % 15 or start.second:
                raise _validation_error("schedule_invalid_start", start=str(start))
            out["start"] = start.hour * 60 + start.minute
        for key in ("heat", "cool"):
            value = entry.get(key)
            if value is None:
                continue
            min_temp, max_temp = limits[key]
            if not min_temp <= value <= max_temp:
                raise _validation_error(
                    "schedule_invalid_temperature",
                    temperature=str(value),
                    min_temp=str(min_temp),
                    max_temp=str(max_temp),
                )
            out[key] = float(value)
        if not {"start", "heat", "cool"} & out.keys():
            raise _validation_error("schedule_nothing_to_change")
        result.append(out)
    return result


async def async_get_schedule(client: AIOSomeComfort, device_id: str) -> ScheduleData:
    """Read the schedule."""
    async with _lock_for(client):
        return await ScheduleClient(client, device_id).get_schedule()


@dataclass
class SetScheduleResult:
    """Outcome of a set_schedule call."""

    dry_run: bool
    diff: list[PeriodChange]
    schedule: ScheduleData

    def as_dict(self, temperature_unit: str | None = None) -> dict[str, Any]:
        """Return the service-response representation."""
        return {
            "dry_run": self.dry_run,
            "changed": bool(self.diff) and not self.dry_run,
            "diff": [c.as_dict() for c in self.diff],
            "schedule": self.schedule.as_dict(temperature_unit),
        }


async def async_set_schedule(
    client: AIOSomeComfort,
    device_id: str,
    entries: list[dict[str, Any]],
    *,
    limits: Limits,
    dry_run: bool = False,
) -> SetScheduleResult:
    """Validate, diff and apply schedule changes.

    No-op diffs and dry runs perform no writes. Otherwise every changed period
    is edited, SendSchedule is called once, and on any failure the pending
    changes are discarded before the error is raised.
    """
    wanted = validate_entries(entries, limits)
    async with _lock_for(client):
        portal = ScheduleClient(client, device_id)
        before = await portal.get_schedule()
        diff = compute_diff(before.periods, wanted)
        if dry_run or not diff:
            return SetScheduleResult(dry_run, diff, before)

        step = "edit"
        current_id = ""
        try:
            for change in diff:
                current_id = change.period.period_id
                await portal.edit_period(
                    current_id,
                    start_minutes=change.start_minutes,
                    heat=change.heat,
                    cool=change.cool,
                )
            step = "send"
            await portal.send()
        except HomeAssistantError as err:
            discarded = True
            try:
                await portal.discard()
            except HomeAssistantError:
                _LOGGER.warning("Honeywell could not discard pending schedule edits")
                discarded = False
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=(
                    "schedule_write_failed"
                    if discarded
                    else "schedule_write_failed_not_discarded"
                ),
                translation_placeholders={
                    "step": step if step == "send" else f"edit of {current_id}",
                    "detail": str(err),
                },
            ) from err

        try:
            after = await portal.get_schedule()
        except HomeAssistantError as err:
            raise _error("schedule_verify_failed", detail=str(err)) from err
        return SetScheduleResult(False, diff, after)


# ---------------------------------------------------------------------------
# Last raw payload (for diagnostics)
# ---------------------------------------------------------------------------

_RAW_KEY: HassKey[dict[str, Any]] = HassKey(f"{DOMAIN}_last_schedule_raw")


def store_last_raw(hass: HomeAssistant, device_id: str, raw: Any) -> None:
    """Remember the last raw GetScheduleData payload for a device."""
    hass.data.setdefault(_RAW_KEY, {})[str(device_id)] = raw


def get_last_raw(hass: HomeAssistant, device_id: str) -> Any | None:
    """Return the last raw payload stored for a device, if any."""
    return hass.data.get(_RAW_KEY, {}).get(str(device_id))
