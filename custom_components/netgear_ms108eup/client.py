"""Communicate with a NETGEAR MS108EUP through its local administration interface."""

import asyncio
import hashlib
import re
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from html.parser import HTMLParser
from http.cookies import CookieError, SimpleCookie
from itertools import zip_longest
from time import monotonic

import aiohttp
from yarl import URL

LOGIN_PATH = "/wmi/login"
PASSWORD_PATH = "/homepage.html"
LED_PATH = "/iss/specific/leds.html"
LED_COMMANDS = {
    "switch.port_leds": "PORT_LED_STATUS",
    "switch.power_led": "PWR_LED_STATUS",
}
PAGES = {
    "dashboard": "/iss/specific/dashboard.html",
    "counters": "/iss/specific/interface_stats.html",
    "poe_config": "/iss/specific/poePortConf.html",
    "poe_status": "/iss/specific/poePortStatus.html",
}
MAX_PAGE_SIZE = 512 * 1024
SESSION_CONFLICT_DELAY = 300
LOGIN_REDIRECT = re.compile(r"""(?:top\.)?location(?:\.href)?\s*=\s*["']/wmi/login["']""", re.I)
SESSION_LIMIT = re.compile(r"\bmax[_-]?sessions?\b", re.I)
BAD_PASSWORD = re.compile(r"\b(?:invalid|incorrect|wrong)\s+password\b", re.I)


class NetgearError(Exception):
    """A switch communication or response error with a credential-free message."""


class AuthenticationError(NetgearError):
    """The switch rejected the password."""


class UnsupportedModel(NetgearError):
    """The login page does not identify this model."""


class SessionConflict(NetgearError):
    """The switch's management sessions are occupied."""


class _ExpiredSession(NetgearError):
    """A previously accepted session is no longer valid."""


class _MissingPage(NetgearError):
    """The firmware does not serve this resource."""


def _token(value: str | None, limit: int = 1024) -> str:
    if not value or len(value) > limit or any(
        not 33 <= ord(char) <= 126 or char in ';,"\\' for char in value
    ):
        raise NetgearError("Invalid switch session parameter")
    return value


class _Page(HTMLParser):
    """Read only the model, login challenge and session markers from HTML."""

    def __init__(self, body: bytes) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._in_title = False
        self.inputs: dict[str, str] = {}
        self._text: list[str] = []
        try:
            self.feed(body.decode("utf-8"))
            self.close()
        except (UnicodeError, ValueError, AssertionError):
            raise NetgearError("Malformed switch HTML") from None
        text = " ".join(self._text)
        self.is_login = (
            "rand" in self.inputs
            or self.title.strip().lower() == "redirect to login"
            or bool(LOGIN_REDIRECT.search(text))
        )
        self.bad_password = bool(BAD_PASSWORD.search(text))
        if SESSION_LIMIT.search(text) or ("maximum" in text.lower() and "session" in text.lower()):
            raise SessionConflict("Switch management sessions are occupied")

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        if tag != "input":
            return
        fields = dict(attrs)
        key = "rand" if fields.get("id") == "rand" else fields.get("name")
        if key in ("Gambit", "rand"):
            if key in self.inputs or len(fields) != len(attrs):
                raise NetgearError("Ambiguous switch session parameter")
            self.inputs[key] = _token(fields.get("value"), 128 if key == "rand" else 1024)

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        self._text.append(data)
        if self._in_title:
            self.title += data


def _session_cookie(headers) -> str | None:
    result = None
    for header in headers.getall("Set-Cookie", []):
        jar = SimpleCookie()
        try:
            jar.load(header)
        except CookieError:
            raise NetgearError("Malformed switch cookie") from None
        if "gambitCookie" in jar:
            if result is not None or len(re.findall(r"(?:^|[;,]\s*)gambitCookie=", header)) > 1:
                raise NetgearError("Ambiguous switch cookie")
            result = _token(jar["gambitCookie"].value)
    return result


class NetgearClient:
    """One serialized login session per switch. The caller owns the HTTP session."""

    def __init__(
        self, session: aiohttp.ClientSession, origin: str, password: str, verify_ssl: bool = True
    ) -> None:
        url = URL(origin)
        if (
            url.scheme not in {"http", "https"} or not url.host or url.user is not None
            or url.password is not None or url.raw_path not in ("", "/") or url.query_string
            or url.fragment
        ):
            raise ValueError("A switch HTTP(S) origin is required")
        if not isinstance(session.cookie_jar, aiohttp.DummyCookieJar):
            raise ValueError("Use a session with an isolated DummyCookieJar")
        self._session = session
        self._origin = url.origin()
        self._password = password
        self._verify_ssl = verify_ssl
        self._cookie: str | None = None
        self._lock = asyncio.Lock()
        self._retry_after = 0.0
        self.generation = 0
        self.unsupported: set[str] = set()

    async def _exchange(
        self, path: str, *, form: dict[str, str] | None = None, cookie: str | None = None
    ) -> tuple[bytes, str | None]:
        headers = {"Accept": "text/html", "Accept-Encoding": "identity"}
        query = {}
        if cookie is not None:
            headers["Cookie"] = f"gambitCookie={cookie}"
            if form is None:
                query["Gambit"] = cookie
                if path == PAGES["poe_status"]:
                    query["GetData"] = "TRUE"
            else:
                form = {**form, "Gambit": cookie}
        try:
            async with self._session.request(
                "POST" if form is not None else "GET",
                self._origin.with_path(path),
                params=query,
                data=form,
                headers=headers,
                ssl=self._verify_ssl,
                timeout=aiohttp.ClientTimeout(total=7),
                allow_redirects=False,
                auto_decompress=False,
                raise_for_status=False,
            ) as response:
                status = response.status
                if 300 <= status < 400:
                    location = response.headers.get("Location", "")
                    # The target is inspected only; no redirect is followed.
                    if SESSION_LIMIT.search(location) and (
                        location.startswith("/") and not location.startswith("//")
                        or location.startswith(f"{self._origin}/")
                    ):
                        raise SessionConflict("Switch management sessions are occupied")
                    if cookie is not None and location in {
                        LOGIN_PATH, str(self._origin.with_path(LOGIN_PATH))
                    }:
                        raise _ExpiredSession("Switch session expired")
                    raise NetgearError("Unexpected switch redirect")
                if status in {401, 403}:
                    if cookie is not None:
                        raise _ExpiredSession("Switch session expired")
                    if path == PASSWORD_PATH:
                        raise AuthenticationError("Switch rejected password")
                if status in {404, 410}:
                    raise _MissingPage("Switch page unavailable")
                if status != 200:
                    raise NetgearError(f"Switch returned HTTP {status}")
                if (
                    (path != LED_PATH and response.content_type not in {"text/html", "application/xhtml+xml"})
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                ):
                    raise NetgearError("Unexpected switch response type")
                if response.content_length is not None and response.content_length > MAX_PAGE_SIZE:
                    raise NetgearError("Switch page too large")
                body = bytearray()
                async for chunk in response.content.iter_chunked(16384):
                    body.extend(chunk)
                    if len(body) > MAX_PAGE_SIZE:
                        raise NetgearError("Switch page too large")
                return bytes(body), _session_cookie(response.headers)
        except (aiohttp.ClientError, OSError, TimeoutError):
            # aiohttp exceptions may include the URL and its required Gambit query.
            raise NetgearError("Could not reach the switch interface") from None

    async def _login(self) -> None:
        body, _ = await self._exchange(LOGIN_PATH)
        landing = await asyncio.to_thread(_Page, body)
        if not re.fullmatch(r"(?:NETGEAR\s+)?MS108EUP", landing.title.strip(), re.I):
            raise UnsupportedModel("Expected an MS108EUP login page")
        challenge = landing.inputs.get("rand")
        if not challenge:
            raise NetgearError("Switch did not provide its login challenge")
        mixed = "".join(a + b for a, b in zip_longest(self._password, challenge, fillvalue=""))
        digest = hashlib.md5(mixed.encode("utf-8"), usedforsecurity=False).hexdigest()
        body, cookie = await self._exchange(PASSWORD_PATH, form={"LoginPassword": digest})
        result = await asyncio.to_thread(_Page, body)
        hidden = result.inputs.get("Gambit")
        if result.is_login or (result.bad_password and not (hidden or cookie)):
            raise AuthenticationError("Switch rejected password")
        if (hidden and cookie and hidden != cookie) or not (hidden or cookie):
            raise NetgearError("Switch did not confirm a management session")
        self._cookie = hidden or cookie
        self.generation += 1

    async def _session_page(self, path: str, form: dict[str, str] | None = None) -> bytes:
        try:
            body, cookie = await self._exchange(path, form=form, cookie=self._cookie)
            page = await asyncio.to_thread(_Page, body)
            if (
                page.is_login
                or cookie not in (None, self._cookie)
                or page.inputs.get("Gambit", self._cookie) != self._cookie
            ):
                raise _ExpiredSession("Switch session expired")
        except _ExpiredSession:
            self._cookie = None
            raise
        return body

    async def _read_dashboard(self) -> bytes:
        return await self._session_page(PAGES["dashboard"])

    async def _read_pages(self) -> dict[str, bytes]:
        pages = {}
        unsupported = set()
        for alias, path in PAGES.items():
            try:
                pages[alias] = await self._session_page(path)
            except (_ExpiredSession, SessionConflict):
                raise
            except NetgearError as error:
                if alias == "dashboard":
                    raise
                if isinstance(error, _MissingPage):
                    unsupported.add(alias)
        self.unsupported = unsupported
        return pages

    @asynccontextmanager
    async def _operation(self):
        async with self._lock:
            if monotonic() < self._retry_after:
                raise SessionConflict("Waiting for a free switch management session")
            try:
                async with asyncio.timeout(45):
                    yield
            except SessionConflict:
                self._retry_after = monotonic() + SESSION_CONFLICT_DELAY
                raise
            except TimeoutError:
                raise NetgearError("Switch request timed out") from None

    async def _authenticated_read[T](self, read: Callable[[], Awaitable[T]]) -> T:
        # If a *cached* session expires, restart the whole batch once to avoid
        # mixing samples from two sessions or retrying a rejected fresh login.
        if self._cookie is not None:
            try:
                return await read()
            except _ExpiredSession:
                pass
        await self._login()
        return await read()

    async def async_read(self) -> dict[str, bytes]:
        """Return one generation of telemetry, renewing an expired cached session once."""
        async with self._operation():
            return await self._authenticated_read(self._read_pages)

    async def async_set_led(
        self, key: str, enabled: bool, read_state: Callable[[bytes], bool]
    ) -> None:
        """Apply one setting and confirm it with an independent dashboard read."""
        if key not in LED_COMMANDS or not isinstance(enabled, bool):
            raise NetgearError("Unknown LED setting")
        async with self._operation():
            dashboard = await self._authenticated_read(self._read_dashboard)
            state = await asyncio.to_thread(read_state, dashboard)
            if not isinstance(state, bool):
                raise NetgearError("Switch did not report this LED setting")
            if state == enabled:
                return
            # Only reads may renew a session and retry. Never repeat a write.
            response = await self._session_page(
                LED_PATH, {LED_COMMANDS[key]: "1" if enabled else "0"}
            )
            if response.strip() != b"SUCCESS":
                raise NetgearError("Switch did not acknowledge the LED setting")
            dashboard = await self._authenticated_read(self._read_dashboard)
            if await asyncio.to_thread(read_state, dashboard) is not enabled:
                raise NetgearError("Switch did not confirm the requested LED state")
