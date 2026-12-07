"""Exercise the actual HTTP client against a loopback-only synthetic switch."""

import asyncio
import unittest
from unittest.mock import patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from custom_components.netgear_ms108eup.client import (
    AuthenticationError,
    LED_PATH,
    LOGIN_PATH,
    MAX_PAGE_SIZE,
    NetgearClient,
    NetgearError,
    PASSWORD_PATH,
    PAGES,
    SessionConflict,
    UnsupportedModel,
)
from custom_components.netgear_ms108eup.data import Document


def html(body, **kwargs):
    return web.Response(text=body, content_type="text/html", **kwargs)


@pytest.mark.usefixtures("socket_enabled")
class ClientTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.overrides = {}
        self.logins = 0
        self.port_leds = True
        self.power_led = True
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self.respond)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.origin = str(server.make_url("/"))
        self.http = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
        self.addAsyncCleanup(self.http.close)
        self.client = NetgearClient(self.http, self.origin, "switch")

    async def respond(self, request):
        form = dict(await request.post())
        query = dict(request.query)
        cookie = request.headers.get("Cookie")
        self.calls.append((request.path, request.method, query, cookie, form))
        if request.path in self.overrides:
            response = self.overrides[request.path](request)
            if response is not None:
                return response
        if request.path == LOGIN_PATH:
            return html('<title>NETGEAR MS108EUP</title><input id="rand" value="42">')
        if request.path == PASSWORD_PATH:
            self.logins += 1
            token = f"synthetic-{self.logins}"
            response = html(f'<input type="hidden" name="Gambit" value="{token}">')
            response.set_cookie("gambitCookie", token)
            return response
        if request.path == LED_PATH:
            if "PORT_LED_STATUS" in form:
                self.port_leds = form["PORT_LED_STATUS"] == "1"
            if "PWR_LED_STATUS" in form:
                self.power_led = form["PWR_LED_STATUS"] == "1"
            return web.Response(body=b"SUCCESS\n")
        if request.path == PAGES["dashboard"]:
            ports = "checked" if self.port_leds else ""
            power = "checked" if self.power_led else ""
            return html(
                f'<input name="portLedStatus" type="checkbox" {ports}>'
                f'<input name="pwrLedStatus" type="checkbox" {power}>'
            )
        if request.path in PAGES.values():
            return html("<p>Test telemetry</p>")
        return web.Response(status=404)

    @staticmethod
    def port_led_state(body):
        return Document(body).checkboxes["portLedStatus"]

    @staticmethod
    def power_led_state(body):
        return Document(body).checkboxes["pwrLedStatus"]

    async def test_led_controls_are_independent(self):
        sequence = (
            ("switch.power_led", self.power_led_state, False, (True, False), "PWR_LED_STATUS"),
            ("switch.port_leds", self.port_led_state, False, (False, False), "PORT_LED_STATUS"),
            ("switch.power_led", self.power_led_state, True, (False, True), "PWR_LED_STATUS"),
            ("switch.port_leds", self.port_led_state, True, (True, True), "PORT_LED_STATUS"),
        )
        for key, read_state, enabled, expected, field in sequence:
            with self.subTest(key=key, enabled=enabled):
                self.calls.clear()
                await self.client.async_set_led(key, enabled, read_state)
                self.assertEqual((self.port_leds, self.power_led), expected)
                self.assertEqual([call for call in self.calls if call[0] == LED_PATH], [
                    (LED_PATH, "POST", {}, "gambitCookie=synthetic-1",
                     {field: str(int(enabled)), "Gambit": "synthetic-1"})
                ])

    async def test_led_writes_are_serialized_and_read_back(self):
        await asyncio.gather(
            self.client.async_set_led("switch.port_leds", False, self.port_led_state),
            self.client.async_set_led("switch.port_leds", True, self.port_led_state),
        )
        await self.client.async_set_led("switch.port_leds", True, self.port_led_state)
        dashboard = PAGES["dashboard"]
        self.assertEqual(
            [call[0] for call in self.calls],
            [LOGIN_PATH, PASSWORD_PATH, dashboard, LED_PATH, dashboard,
             dashboard, LED_PATH, dashboard, dashboard],
        )
        writes = [call for call in self.calls if call[0] == LED_PATH]
        self.assertEqual(writes, [
            (LED_PATH, "POST", {}, "gambitCookie=synthetic-1",
             {"PORT_LED_STATUS": value, "Gambit": "synthetic-1"})
            for value in ("0", "1")
        ])

    async def test_led_preflight_must_recognize_the_device_and_setting(self):
        def wrong_device(_):
            raise NetgearError("Wrong device")

        with self.assertRaisesRegex(NetgearError, "Wrong device"):
            await self.client.async_set_led("switch.port_leds", False, wrong_device)
        with self.assertRaisesRegex(NetgearError, "did not report"):
            await self.client.async_set_led("switch.port_leds", False, lambda _: None)
        count = len(self.calls)
        for key, value in (("switch.dhcp", False), ("switch.port_leds", "off")):
            with self.subTest(key=key), self.assertRaises(NetgearError):
                await self.client.async_set_led(key, value, self.port_led_state)
        self.assertEqual(len(self.calls), count)
        self.assertNotIn(LED_PATH, [call[0] for call in self.calls])

    async def test_led_readback_detects_unapplied_command(self):
        self.overrides[LED_PATH] = lambda _: html("SUCCESS")
        with self.assertRaisesRegex(NetgearError, "did not confirm"):
            await self.client.async_set_led("switch.port_leds", False, self.port_led_state)
        self.assertEqual([call[0] for call in self.calls].count(LED_PATH), 1)

    async def test_led_preflight_renews_a_stale_session_before_post(self):
        await self.client.async_read()
        self.calls.clear()
        self.overrides[PAGES["dashboard"]] = lambda request: (
            web.Response(status=403) if request.query["Gambit"] == "synthetic-1" else None
        )
        await self.client.async_set_led("switch.port_leds", False, self.port_led_state)
        self.assertEqual(
            [call[0] for call in self.calls],
            [PAGES["dashboard"], LOGIN_PATH, PASSWORD_PATH, PAGES["dashboard"],
             LED_PATH, PAGES["dashboard"]],
        )
        self.assertEqual(self.calls[-2][4]["Gambit"], "synthetic-2")

    async def test_ambiguous_led_write_never_retries(self):
        def disconnected(request):
            request.transport.close()
            return html("SUCCESS")

        for response in (
            disconnected,
            lambda _: html("NOT SUCCESS"),
            lambda _: web.Response(status=503),
            lambda _: web.Response(status=302, headers={"Location": LOGIN_PATH}),
            lambda _: html('<title>Redirect to login</title>'),
        ):
            with self.subTest(response=response):
                self.calls.clear()
                self.overrides[LED_PATH] = response
                with self.assertRaises(NetgearError):
                    await self.client.async_set_led("switch.port_leds", False, self.port_led_state)
                self.assertEqual(self.calls[-1][0], LED_PATH)
                self.assertEqual([call[0] for call in self.calls].count(LED_PATH), 1)

    async def test_login_read_and_session_reuse(self):
        results = await asyncio.gather(self.client.async_read(), self.client.async_read())
        for result in results:
            self.assertEqual(list(result), list(PAGES))
        self.assertEqual(self.logins, 1)
        self.assertEqual(self.client.generation, 1)
        self.assertEqual(
            self.calls[:2],
            [
                (LOGIN_PATH, "GET", {}, None, {}),
                (PASSWORD_PATH, "POST", {}, None, {"LoginPassword": "62087a4085cf91172ec1f6878c28a58c"}),
            ],
        )
        self.assertEqual([x[0] for x in self.calls[2:]], list(PAGES.values()) * 2)
        for path, method, query, cookie, form in self.calls[2:]:
            expected = {"Gambit": "synthetic-1"}
            if path == PAGES["poe_status"]:
                expected["GetData"] = "TRUE"
            self.assertEqual((method, query, cookie, form), ("GET", expected, "gambitCookie=synthetic-1", {}))

    async def test_model_and_challenge_checked_before_sending_digest(self):
        self.overrides[LOGIN_PATH] = lambda _: html('<title>Other switch</title><input id="rand" value="42">')
        with self.assertRaises(UnsupportedModel):
            await self.client.async_read()
        self.overrides[LOGIN_PATH] = lambda _: html("<title>MS108EUP</title>")
        with self.assertRaises(NetgearError):
            await self.client.async_read()
        self.assertEqual([item[0] for item in self.calls], [LOGIN_PATH, LOGIN_PATH])

    async def test_rejection_and_session_limit_are_distinct(self):
        self.overrides[PASSWORD_PATH] = lambda _: html('<title>MS108EUP</title><input id="rand" value="7">')
        with self.assertRaises(AuthenticationError):
            await self.client.async_read()
        self.overrides[PASSWORD_PATH] = lambda _: html("<p>Maximum number of sessions reached</p>")
        with self.assertRaises(SessionConflict):
            await self.client.async_read()
        self.assertEqual(len(self.calls), 4)

    async def test_explicit_invalid_password_response(self):
        self.overrides[PASSWORD_PATH] = lambda _: html("<script>alert('Invalid Password');</script>")
        with self.assertRaises(AuthenticationError):
            await self.client.async_read()

    async def test_max_sessions_script_cools_down_before_retry(self):
        self.overrides[PASSWORD_PATH] = lambda _: html("<script>location.href='/wmi/MaxSessions';</script>")
        with patch("custom_components.netgear_ms108eup.client.monotonic") as clock:
            clock.return_value = 10
            with self.assertRaises(SessionConflict):
                await self.client.async_read()
            self.overrides.clear()
            clock.return_value = 300
            with self.assertRaises(SessionConflict):
                await self.client.async_read()
            self.assertEqual(len(self.calls), 2)
            clock.return_value = 310
            self.assertEqual(set(await self.client.async_read()), set(PAGES))

    async def test_max_sessions_redirect_not_followed(self):
        self.overrides[PASSWORD_PATH] = lambda _: web.Response(status=302, headers={"Location": "/wmi/MaxSessions"})
        with self.assertRaises(SessionConflict):
            await self.client.async_read()
        self.assertEqual(len(self.calls), 2)

    async def test_expired_cached_session_restarts_whole_poll(self):
        await self.client.async_read()
        self.calls.clear()
        self.overrides[PAGES["counters"]] = lambda request: (
            html('<script>top.location.href = "/wmi/login";</script>')
            if request.query["Gambit"] == "synthetic-1" else None
        )
        self.assertEqual(set(await self.client.async_read()), set(PAGES))
        self.assertEqual(self.client.generation, 2)
        self.assertEqual(
            [item[0] for item in self.calls],
            [PAGES["dashboard"], PAGES["counters"], LOGIN_PATH, PASSWORD_PATH, *PAGES.values()],
        )

    async def test_expiry_immediately_after_login_does_not_loop(self):
        self.overrides[PAGES["dashboard"]] = lambda _: web.Response(status=302, headers={"Location": LOGIN_PATH})
        with self.assertRaises(NetgearError):
            await self.client.async_read()
        self.assertEqual(self.logins, 1)
        self.assertEqual(len(self.calls), 3)

    async def test_optional_page_errors_do_not_remove_healthy_pages(self):
        self.overrides[PAGES["counters"]] = lambda _: web.Response(status=404)
        self.overrides[PAGES["poe_config"]] = lambda _: html("X" * (MAX_PAGE_SIZE + 1))
        pages = await self.client.async_read()
        self.assertEqual(set(pages), {"dashboard", "poe_status"})
        self.assertEqual(self.client.unsupported, {"counters"})
        self.overrides.clear()
        self.assertEqual(set(await self.client.async_read()), set(PAGES))
        self.assertFalse(self.client.unsupported)

    async def test_redirect_is_never_followed(self):
        self.overrides[PAGES["dashboard"]] = lambda _: web.Response(status=302, headers={"Location": "/unexpected"})
        with self.assertRaisesRegex(NetgearError, "redirect"):
            await self.client.async_read()
        self.assertEqual(len(self.calls), 3)

    async def test_inconsistent_login_response_fails_before_reads(self):
        def mismatch(_):
            reply = html('<input name="Gambit" value="one">')
            reply.set_cookie("gambitCookie", "two")
            return reply

        self.overrides[PASSWORD_PATH] = mismatch
        with self.assertRaises(NetgearError):
            await self.client.async_read()
        self.assertEqual(len(self.calls), 2)

    async def test_network_exception_does_not_disclose_the_query(self):
        with patch.object(self.http, "request", side_effect=aiohttp.ClientConnectionError("private query")):
            with self.assertRaises(NetgearError) as caught:
                await self.client.async_read()
        self.assertNotIn("private query", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)

    async def test_invalid_origin_rejected(self):
        for suffix in ("sub/path", "?key=value", "#fragment"):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                NetgearClient(self.http, self.origin + suffix, "switch")
