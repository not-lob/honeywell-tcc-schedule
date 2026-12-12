"""A fake TCC portal behind a real AIOSomeComfort client (no network).

The behaviour (endpoints, response types, form shape) is ASSUMED, see
schedule_fixtures.py.
"""

from dataclasses import dataclass
import json
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qsl, urlsplit

from aiosomecomfort import AIOSomeComfort
from yarl import URL

from custom_components.honeywell.schedule import parse_start_time

from .schedule_fixtures import LOGIN_PAGE, make_schedule, render_form, wrap

BASE = "https://mytotalconnectcomfort.com"
PASSWORD = "s3cr3t-pw-do-not-log"
USERNAME = "someone@example.com"


class FakeResponse:
    """Just enough of aiohttp.ClientResponse for the client helpers."""

    def __init__(
        self, status: int, body: str, content_type: str, url: str, history=()
    ) -> None:
        """Initialise."""
        self.status = status
        self._body = body
        self.content_type = content_type
        self.url = URL(url)
        self.history = history
        self.cookies: dict[str, Any] = {}

    async def text(self) -> str:
        """Return the body."""
        return self._body

    async def json(self) -> Any:
        """Return the parsed body."""
        return json.loads(self._body)


@dataclass
class Request:
    """A recorded request."""

    method: str
    path: str
    query: str
    body: str | None
    headers: dict[str, str]

    @property
    def form(self) -> list[tuple[str, str]]:
        """Return the form-encoded body as pairs."""
        return parse_qsl(self.body or "", keep_blank_values=True)


class FakePortal:
    """In-memory portal with pending/committed schedule state."""

    def __init__(
        self,
        *,
        start_shape: str = "hours_minutes",
        form_style: str = "24h",
        temps_as_strings: bool = False,
    ) -> None:
        """Initialise."""
        self.form_style = form_style
        self.committed = make_schedule(
            start_shape=start_shape, temps_as_strings=temps_as_strings
        )
        self.pending: dict[str, dict[str, Any]] = {}
        self.requests: list[Request] = []
        self.logins = 0
        # failure / expiry injection
        self.expire_next: str | None = None  # "401" or "login_page"
        self.expire_always = False
        self.fail_reread = False
        self.fail_edit_number: int | None = None  # fail the nth edit POST
        self.fail_send = False
        self.fail_discard = False
        self._edits = 0
        self.sent = False

    # -- helpers ---------------------------------------------------------
    def period(self, pid: str) -> dict[str, Any]:
        """Return the pending-or-committed period."""
        if pid in self.pending:
            return self.pending[pid]
        return next(p for p in self.committed if p["PeriodID"] == pid)

    def current(self) -> list[dict[str, Any]]:
        """Return the schedule as the session sees it."""
        return [self.period(p["PeriodID"]) for p in self.committed]

    def writes(self) -> list[Request]:
        """Return requests that change or may change server state."""
        return [
            r
            for r in self.requests
            if r.method == "post" and "GetScheduleData" not in r.path
        ]

    def paths(self) -> list[str]:
        """Return 'METHOD last-path-segment' for each request."""
        return [
            f"{r.method.upper()} {r.path.rsplit('/', 2)[-2]}/{r.path.rsplit('/', 1)[-1]}"
            for r in self.requests
        ]

    # -- handler ---------------------------------------------------------
    def _reply(self, status, body, ctype="application/json", url=None, history=()):
        return FakeResponse(status, body, ctype, url or f"{BASE}/portal", history)

    async def handle(
        self, method: str, url: str, data: str | None, headers: dict[str, str]
    ) -> FakeResponse:
        """Route one request."""
        parts = urlsplit(url)
        req = Request(method, parts.path, parts.query, data, dict(headers))
        self.requests.append(req)
        if self.expire_always:
            return self._reply(401, "", "text/plain", url)
        if self.expire_next:
            kind, self.expire_next = self.expire_next, None
            if kind == "401":
                return self._reply(401, "", "text/plain", url)
            return self._reply(
                200, LOGIN_PAGE, "text/html", f"{BASE}/portal/Account/LogOn", [object()]
            )
        path = parts.path
        if path.startswith("/portal/Device/Menu/GetScheduleData/"):
            if self.fail_reread and not self.pending and self.sent:
                return self._reply(500, "boom", "text/plain", url)
            return self._reply(200, json.dumps(wrap(self.current())), url=url)
        if path.startswith("/portal/Device/Menu/EditScheduledPeriod/"):
            if method == "get":
                pid = dict(parse_qsl(parts.query))["period"]
                return self._reply(
                    200,
                    render_form(self.period(pid), style=self.form_style),
                    "text/html",
                    url,
                )
            self._edits += 1
            if self.fail_edit_number == self._edits:
                return self._reply(500, "boom", "text/plain", url)
            form = req.form
            fields = dict(form)
            day, ptype = (
                fields["PeriodTemplate.Day"],
                fields["PeriodTemplate.PeriodType"],
            )
            pid = f"{day}_{ptype}"
            updated = dict(self.period(pid))
            minutes = parse_start_time(fields["PeriodTemplate.StartTime"])
            updated["StartTime"] = {"Hours": minutes // 60, "Minutes": minutes % 60}
            updated["HeatSetpoint"] = float(fields["PeriodTemplate.HeatSetpoint"])
            updated["CoolSetpoint"] = float(fields["PeriodTemplate.CoolSetpoint"])
            self.pending[pid] = updated
            return self._reply(200, json.dumps({"Success": True}), url=url)
        if path.startswith("/portal/Device/Menu/SendSchedule"):
            if self.fail_send:
                return self._reply(500, "boom", "text/plain", url)
            self.committed = self.current()
            self.pending = {}
            self.sent = True
            return self._reply(200, json.dumps({"Success": True}), url=url)
        if path.startswith("/portal/Device/Menu/DiscardChangesInSchedule"):
            if self.fail_discard:
                return self._reply(500, "boom", "text/plain", url)
            self.pending = {}
            return self._reply(200, "{}", url=url)
        return self._reply(404, "", "text/plain", url)


class FakeSession:
    """Stands in for the aiohttp session the client owns."""

    def __init__(self, portal: FakePortal) -> None:
        """Initialise."""
        self.portal = portal
        self.cookie_jar = AsyncMock()

    async def get(self, url, **kwargs):
        """Fake GET."""
        return await self.portal.handle(
            "get", str(url), kwargs.get("data"), kwargs["headers"]
        )

    async def post(self, url, **kwargs):
        """Fake POST."""
        return await self.portal.handle(
            "post", str(url), kwargs.get("data"), kwargs["headers"]
        )


def make_client(portal: FakePortal) -> AIOSomeComfort:
    """Return a real client wired to the fake portal; login is a counter."""
    client = AIOSomeComfort(USERNAME, PASSWORD, session=FakeSession(portal))

    async def _login() -> None:
        portal.logins += 1

    client.login = AsyncMock(side_effect=_login)
    return client
