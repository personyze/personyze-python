"""The integrations inside the real frameworks, through each one's own test client.

Skipped where a framework is not installed - the package depends on none of
them. The test app's virtualenv has all three::

    cd for-developer/pythonsdk-test && .venv/bin/python -m unittest discover -s ../../src/sdk/python/tests -t ../../src/sdk/python
"""

from __future__ import annotations

import importlib.util
import json
import unittest
from unittest import mock

from personyze import AsyncClient
from personyze.web import COOKIE_NEW, COOKIE_USER

from .support import API_KEY, AsyncRouted, status
from .test_web import PAGE, deciding, routed, session_for

HAS_DJANGO = importlib.util.find_spec("django") is not None
HAS_FLASK = importlib.util.find_spec("flask") is not None
HAS_STARLETTE = importlib.util.find_spec("starlette") is not None and importlib.util.find_spec("httpx") is not None

INJECTED = '<div id="hero"><b>Hi</b></div>'


def lost_then_answered():
    """A decision whose first answers are lost (a 503), then answered - by an
    account that mints 64-bit ids, so the guest's 32-bit id is replaced."""
    tracker = deciding(mints64=True)
    lose = [True]

    def decision(body):
        answer = tracker(body)
        return status(503, "the answer was lost") if lose[0] else answer

    return routed(decision=decision), lose


def visitor_cookie_lines(set_cookie_headers):
    """The Set-Cookie lines of _pz_uid and _pz_new, by name."""
    return {line.split("=", 1)[0]: line for line in set_cookie_headers if line.split("=", 1)[0] in (COOKIE_USER, COOKIE_NEW)}


# -- Django ----------------------------------------------------------------------

def django_page(request):
    from django.http import HttpResponse

    return HttpResponse(PAGE)


def django_both(request):
    from django.http import JsonResponse

    decisions = request.personyze.decide("urn:doc")
    reported = request.personyze.report_executed(decisions.action_ids[0])
    return JsonResponse({"user": str(request.personyze.user_id), "reported": reported.session_id})


urlpatterns = []
if HAS_DJANGO:
    from django.urls import path

    urlpatterns = [path("", django_page), path("both", django_both)]


@unittest.skipUnless(HAS_DJANGO, "Django is not installed")
class TestDjango(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import django
        from django.conf import settings

        if not settings.configured:
            settings.configure(
                SECRET_KEY="test",
                ROOT_URLCONF=__name__,
                ALLOWED_HOSTS=["*"],
                INSTALLED_APPS=["django.contrib.sessions"],
                MIDDLEWARE=[
                    "django.contrib.sessions.middleware.SessionMiddleware",
                    "personyze.contrib.django.PersonyzeMiddleware",
                ],
                SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies",
                PERSONYZE_API_KEY=API_KEY,
                PERSONYZE_INJECT=True,
                PERSONYZE_COOKIE={"secure": False},
            )
            django.setup()
        elif getattr(settings, "ROOT_URLCONF", None) != __name__:
            raise unittest.SkipTest("Django is already configured by another module in this process")

    def client(self, transport):
        from django.test import Client as DjangoClient

        patcher = mock.patch("personyze.client.default_transport", return_value=transport)
        patcher.start()
        self.addCleanup(patcher.stop)
        return DjangoClient()

    def test_injects_and_keeps_the_session_in_djangos(self):
        transport = routed()
        c = self.client(transport)
        response = c.get("/", HTTP_ACCEPT="text/html")
        body = response.content.decode()
        self.assertIn(INJECTED, body)
        if response.has_header("Content-Length"):
            self.assertEqual(response["Content-Length"], str(len(response.content)))
        self.assertIn(COOKIE_USER, response.cookies)
        self.assertIn("sessionid", response.cookies)
        uid = response.cookies[COOKIE_USER].value
        # The next page continues the session kept in Django's.
        c.get("/", HTTP_ACCEPT="text/html")
        sent = transport.wait_for(4)
        decisions = [b for b in sent if b["commands"][0][0] == "Navigate"]
        self.assertEqual(decisions[1].get("session_id"), session_for(uid))

    def test_decide_and_report_in_one_view(self):
        transport = routed()
        answer = json.loads(self.client(transport).get("/both", HTTP_ACCEPT="application/json").content)
        self.assertEqual(answer["reported"], session_for(answer["user"]))
        self.assertNotIn("new_session", transport.bodies()[1])

    def test_the_visitor_cookies(self):
        # Neither is HttpOnly (SPEC 1), and _pz_new, once an answer names the
        # id, is cleared - expired at once.
        transport, lose = lost_then_answered()
        c = self.client(transport)
        first = visitor_cookie_lines(str(m).split(": ", 1)[1] for m in c.get("/", HTTP_ACCEPT="text/html").cookies.values())
        self.assertEqual(set(first), {COOKIE_USER, COOKIE_NEW})
        lose[0] = False
        second = visitor_cookie_lines(str(m).split(": ", 1)[1] for m in c.get("/", HTTP_ACCEPT="text/html").cookies.values())
        self.assertIn('max-age=0', second[COOKIE_NEW].lower())
        for line in list(first.values()) + list(second.values()):
            self.assertNotIn("httponly", line.lower(), line)


# -- Flask -----------------------------------------------------------------------

@unittest.skipUnless(HAS_FLASK, "Flask is not installed")
class TestFlask(unittest.TestCase):
    def app(self, transport, **kwargs):
        from flask import Flask, jsonify

        from personyze.contrib.flask import Personyze

        patcher = mock.patch("personyze.client.default_transport", return_value=transport)
        patcher.start()
        self.addCleanup(patcher.stop)
        app = Flask(__name__)
        app.secret_key = "test"
        app.config["PERSONYZE_API_KEY"] = API_KEY
        personyze = Personyze(app, cookie={"secure": False}, **kwargs)

        @app.get("/")
        def page():
            return PAGE

        @app.get("/both")
        def both():
            decisions = personyze.visitor.decide("urn:doc")
            reported = personyze.visitor.report_executed(decisions.action_ids[0])
            return jsonify(user=str(personyze.visitor.user_id), reported=reported.session_id)

        return app.test_client()

    def test_injects(self):
        transport = routed()
        c = self.app(transport, inject=True)
        response = c.get("/", headers={"Accept": "text/html"})
        self.assertIn(INJECTED, response.get_data(as_text=True))
        self.assertEqual(response.headers["Content-Length"], str(len(response.get_data())))
        self.assertIsNotNone(c.get_cookie(COOKIE_USER))
        self.assertIsNotNone(c.get_cookie("session"))

    def test_decide_and_report_in_one_view(self):
        transport = routed()
        answer = self.app(transport).get("/both", headers={"Accept": "application/json"}).get_json()
        self.assertEqual(answer["reported"], session_for(answer["user"]))

    def test_tracker(self):
        transport = routed(decision=deciding(handoff=True))
        body = self.app(transport, tracker=True).get("/", headers={"Accept": "text/html"}).get_data(as_text=True)
        self.assertIn("window._S_T_SSR=", body)
        self.assertIn('data-pz-action="240"', body)

    def test_the_visitor_cookies(self):
        # Neither is HttpOnly (SPEC 1), and _pz_new, once an answer names the
        # id, is cleared - expired at once. A guest's first answer lost: the
        # id goes out with _pz_new; the next page's answer names it.
        transport, lose = lost_then_answered()
        c = self.app(transport, inject=True)
        first = visitor_cookie_lines(c.get("/", headers={"Accept": "text/html"}).headers.getlist("Set-Cookie"))
        self.assertEqual(set(first), {COOKIE_USER, COOKIE_NEW})
        self.assertTrue(first[COOKIE_NEW].startswith(COOKIE_NEW + "=1;"), first[COOKIE_NEW])
        lose[0] = False
        second = visitor_cookie_lines(c.get("/", headers={"Accept": "text/html"}).headers.getlist("Set-Cookie"))
        self.assertEqual(set(second), {COOKIE_USER, COOKIE_NEW}, "the id the answer named, and _pz_new cleared")
        self.assertIn("Max-Age=0", second[COOKIE_NEW])
        page_two = [b for b in transport.bodies() if b["commands"][0][0] == "Navigate"][-1]  # not the executed report sent after it
        self.assertTrue(page_two["pz_visitor_new"], "page 2 went as new")
        for line in list(first.values()) + list(second.values()):
            self.assertNotIn("HttpOnly", line)


# -- Starlette -------------------------------------------------------------------

@unittest.skipUnless(HAS_STARLETTE, "Starlette or httpx is not installed")
class TestStarlette(unittest.TestCase):
    def app(self, transport, **kwargs):
        from starlette.applications import Starlette
        from starlette.responses import HTMLResponse, JSONResponse
        from starlette.routing import Route

        from personyze.contrib.asgi import PersonyzeASGI

        async def page(request):
            return HTMLResponse(PAGE)

        async def both(request):
            visitor = request.state.personyze
            decisions = await visitor.decide("urn:doc")
            reported = await visitor.report_executed(decisions.action_ids[0])
            return JSONResponse({"user": str(visitor.user_id), "reported": reported.session_id})

        app = Starlette(routes=[Route("/", page), Route("/both", both)])
        client = AsyncClient(API_KEY, transport=AsyncRouted(transport), on_error=lambda e: None)
        app.add_middleware(PersonyzeASGI, client=client, cookie={"secure": False}, **kwargs)
        from starlette.testclient import TestClient

        return TestClient(app)

    def test_injects(self):
        with self.app(routed(), inject=True) as c:
            response = c.get("/", headers={"Accept": "text/html"})
        self.assertIn(INJECTED, response.text)
        self.assertEqual(response.headers["content-length"], str(len(response.content)))
        self.assertIn(COOKIE_USER, response.cookies)

    def test_decide_and_report_in_one_handler(self):
        with self.app(routed()) as c:
            answer = c.get("/both", headers={"Accept": "application/json"}).json()
        self.assertEqual(answer["reported"], session_for(answer["user"]))


if __name__ == "__main__":
    unittest.main()
