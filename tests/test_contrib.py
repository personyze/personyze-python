"""Framework glue, with the frameworks stubbed - these run where neither is installed.

test_frameworks.py drives the real Django, Flask and Starlette when they are.
"""

from __future__ import annotations

import types
import unittest

from personyze import AnonymousId, Client, ConfigurationError, TransportError
from personyze.web import COOKIE_NEW, COOKIE_SESSION, COOKIE_USER, Visitor

from .support import API_KEY, FakeTransport, ok
from .test_sessions import FakeDjangoSession, install_stub


def stub_django(case: unittest.TestCase, **settings_values) -> types.SimpleNamespace:
    django = types.ModuleType("django")
    conf = types.ModuleType("django.conf")
    settings = types.SimpleNamespace(**settings_values)
    conf.settings = settings  # type: ignore[attr-defined]
    install_stub("django", django, case)
    install_stub("django.conf", conf, case)
    return settings


class FakeRequest:
    """What PersonyzeMiddleware reads of a Django request."""

    def __init__(self, session=None, user=None, cookies=None):
        self.method = "GET"
        self.META = {"REMOTE_ADDR": "203.0.113.5"}
        self.headers = {"Accept": "application/json", "User-Agent": "Mozilla/5.0 (X11; Linux)"}
        self.COOKIES = cookies or {}
        if session is not None:
            self.session = session
        if user is not None:
            self.user = user

    def build_absolute_uri(self):
        return "https://shop.example/"


class FakeResponse:
    status_code = 200
    streaming = False

    def __init__(self):
        self.cookies = {}

    def get(self, name, default=None):
        return {"Content-Type": "application/json"}.get(name, default)

    def set_cookie(self, name, value, **kwargs):
        self.cookies[name] = (value, kwargs)


def middleware_with(get_response, transport):
    from personyze.contrib.django import PersonyzeMiddleware

    middleware = PersonyzeMiddleware(get_response)
    middleware.client._transport = transport  # inject, no network in tests
    return middleware


class TestDjangoMiddleware(unittest.TestCase):
    def test_attaches_a_visitor_bound_to_the_request_session(self):
        stub_django(self, PERSONYZE_API_KEY=API_KEY)
        seen = {}

        def get_response(request):
            seen["visitor"] = request.personyze
            request.personyze.decide("doc")
            return FakeResponse()

        transport = FakeTransport(ok({"session_id": "s1"}))
        request = FakeRequest(session=FakeDjangoSession())
        middleware_with(get_response, transport)(request)

        self.assertIsInstance(seen["visitor"], Visitor)
        self.assertEqual(request.session["personyze_session_id"], "s1")

    def test_the_logged_in_user_is_the_visitor_and_a_guest_gets_a_cookie(self):
        stub_django(self, PERSONYZE_API_KEY=API_KEY)
        seen = []

        def get_response(request):
            seen.append(request.personyze.user_id)
            return FakeResponse()

        middleware = middleware_with(get_response, FakeTransport(ok()))
        user = types.SimpleNamespace(is_authenticated=True, pk=42)
        middleware(FakeRequest(session=FakeDjangoSession(), user=user))
        guest = types.SimpleNamespace(is_authenticated=False, pk=None)
        response = middleware(FakeRequest(session=FakeDjangoSession(), user=guest))
        self.assertEqual(seen[0], 42)
        # A guest is Personyze's own visitor id, sent as pz_visitor_id.
        self.assertIsInstance(seen[1], AnonymousId)
        self.assertGreaterEqual(int(seen[1].id), 500_000_000)
        self.assertEqual(response.cookies[COOKIE_USER][0], seen[1].id)
        # Still new - nothing named it - and the browser keeps that beside it,
        # with the same attributes; neither is HttpOnly (SPEC 1).
        value, kwargs = response.cookies[COOKIE_NEW]
        self.assertEqual(value, "1")
        self.assertEqual(kwargs, response.cookies[COOKIE_USER][1])
        self.assertIs(kwargs["httponly"], False)

    def test_missing_api_key_fails_at_startup_not_at_render_time(self):
        stub_django(self)
        from personyze.contrib.django import PersonyzeMiddleware

        with self.assertRaises(ConfigurationError):
            PersonyzeMiddleware(lambda request: None)

    def test_without_sessions_the_session_goes_into_a_cookie_not_memory(self):
        # A process-memory store would re-bucket visitors at random across workers.
        stub_django(self, PERSONYZE_API_KEY=API_KEY)

        def get_response(request):
            request.personyze.decide("doc")
            return FakeResponse()

        middleware = middleware_with(get_response, FakeTransport(ok({"session_id": "s 1"})))
        with self.assertLogs("personyze", level="WARNING"):
            response = middleware(FakeRequest())
        self.assertEqual(response.cookies[COOKIE_SESSION][0], "s%201")

    def test_settings_drive_the_configuration(self):
        heard = []
        stub_django(
            self,
            PERSONYZE_API_KEY=API_KEY,
            PERSONYZE_BASE_URL="https://api.personyze.com",
            PERSONYZE_TIMEOUT=2.5,
            PERSONYZE_ON_ERROR=heard.append,
        )
        from personyze.contrib.django import client_from_settings

        client = client_from_settings()
        self.assertEqual(client.base_url, "https://api.personyze.com")
        self.assertIn("timeout=2.5", repr(client))
        # The middleware used to build its client with no on_error at all.
        client._transport = FakeTransport(TransportError("connection failed: refused"))
        client.decide(1, "doc")
        self.assertEqual([e.operation for e in heard], ["decide"])


class FakeFlaskApp:
    def __init__(self, **config):
        self.config = dict(config)
        self.extensions = {}


class TestFlaskExtension(unittest.TestCase):
    def setUp(self):
        # The extension's default store reads `flask.session`, so even the
        # constructor needs the module to exist.
        self.flask = types.ModuleType("flask")
        self.flask.session = {}  # type: ignore[attr-defined]
        self.flask.current_app = None  # type: ignore[attr-defined]
        install_stub("flask", self.flask, self)

    def test_registers_a_client_on_the_app(self):
        from personyze.contrib.flask import EXTENSION_NAME, Personyze

        app = FakeFlaskApp(PERSONYZE_API_KEY=API_KEY, PERSONYZE_BASE_URL="https://api.personyze.com")
        extension = Personyze(app)

        self.assertIs(app.extensions[EXTENSION_NAME], extension.client)
        self.assertIsInstance(extension.client, Client)
        self.assertEqual(extension.client.base_url, "https://api.personyze.com")

    def test_client_writes_the_session_into_the_flask_session(self):
        from personyze.contrib.flask import Personyze

        flask = self.flask
        app = FakeFlaskApp(PERSONYZE_API_KEY=API_KEY)
        extension = Personyze(app)
        transport = FakeTransport(ok({"session_id": "s1"}))
        extension.client._transport = transport

        extension.client.decide(9, "doc")

        self.assertEqual(flask.session["personyze_session_id"], "s1")

    def test_missing_config_key_fails_at_init_app(self):
        from personyze.contrib.flask import Personyze

        with self.assertRaises(ConfigurationError):
            Personyze(FakeFlaskApp())

    def test_uninitialised_extension_says_so(self):
        from personyze.contrib.flask import Personyze

        with self.assertRaises(ConfigurationError):
            Personyze().client


if __name__ == "__main__":
    unittest.main()
