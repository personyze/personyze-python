"""Django middleware: ``request.personyze``, the visitor.

Add to ``MIDDLEWARE`` **after** ``SessionMiddleware`` (the Personyze session is
kept inside Django's), after ``AuthenticationMiddleware`` (the logged-in user is
the visitor), and after ``GZipMiddleware`` if you use it (the content goes into
the HTML before it is compressed)::

    MIDDLEWARE = [
        "django.middleware.gzip.GZipMiddleware",
        ...,
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "personyze.contrib.django.PersonyzeMiddleware",
    ]

    PERSONYZE_API_KEY = os.environ["PERSONYZE_API_KEY"]

Then, in a view::

    decisions = request.personyze.decide("urn:personyze:doc:checkout")
    if decisions.has(88):
        request.personyze.report_executed(88)

``request.personyze`` is bound to the visitor: the logged-in user's ``pk``, or
an anonymous id in a cookie for a guest (the README used to pass
``request.user.pk``, which is ``None`` for every guest - and made every guest one
visitor). Settings, all optional but the key:

* ``PERSONYZE_BASE_URL``, ``PERSONYZE_TIMEOUT``, ``PERSONYZE_RETRIES``;
* ``PERSONYZE_ON_ERROR`` - a callable or its dotted path, given every failure;
  without it they go to the ``personyze`` logger;
* ``PERSONYZE_IDENTIFY`` - ``identify(request)`` -> your id for the visitor;
* ``PERSONYZE_INJECT`` - put the decided actions' content into each HTML page's
  placeholders; ``PERSONYZE_DOCUMENT`` / ``PERSONYZE_ON_INJECT`` as in
  :class:`~personyze.web.Options`;
* ``PERSONYZE_TRACKER`` - and the Personyze tag, which takes the visit over;
* ``PERSONYZE_COOKIE`` - a dict of :class:`~personyze.web.CookieOptions` fields.

The client is built once at startup; each request gets a visitor bound to its
own session.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from ..client import DEFAULT_BASE_URL, DEFAULT_TIMEOUT, MAX_RETRIES, Client
from ..errors import ConfigurationError, PersonyzeError
from ..sessions import DEFAULT_KEY_NAME
from ..web import CookieOptions, Options, Personalizer, RequestView, Visitor, encode_cookie, is_personalizable

__all__ = ["PersonyzeMiddleware", "client_from_settings", "REQUEST_ATTR"]

logger = logging.getLogger("personyze")

#: Attribute the middleware attaches the visitor to.
REQUEST_ATTR = "personyze"


def _setting(settings: Any, name: str, default: Any = None) -> Any:
    """A setting that may be the thing or its dotted path."""
    value = getattr(settings, name, default)
    if isinstance(value, str) and value and name not in ("PERSONYZE_API_KEY", "PERSONYZE_BASE_URL"):
        from django.utils.module_loading import import_string

        return import_string(value)
    return value


def client_from_settings(on_error: Optional[Callable[[PersonyzeError], Any]] = None) -> Client:
    """Build a client from ``settings``: ``PERSONYZE_API_KEY`` and friends.

    Read at call time rather than import time so ``settings`` is configured by
    the time we touch it, and so a test can override it with
    ``@override_settings``. ``on_error`` defaults to ``PERSONYZE_ON_ERROR`` -
    the middleware used to build its client with none and read no setting, so
    a Django site could only hear of a failure by scraping a logger.
    """
    from django.conf import settings  # lazy: keeps `import personyze` Django-free

    api_key = getattr(settings, "PERSONYZE_API_KEY", None)
    if not api_key:
        raise ConfigurationError(
            "settings.PERSONYZE_API_KEY is not set; PersonyzeMiddleware cannot start"
        )
    return Client(
        api_key,
        base_url=getattr(settings, "PERSONYZE_BASE_URL", DEFAULT_BASE_URL),
        timeout=getattr(settings, "PERSONYZE_TIMEOUT", DEFAULT_TIMEOUT),
        retries=getattr(settings, "PERSONYZE_RETRIES", MAX_RETRIES),
        on_error=on_error or _setting(settings, "PERSONYZE_ON_ERROR"),
    )


def _default_identify(request: Any) -> Any:
    """The logged-in user, when ``django.contrib.auth`` says there is one."""
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        return user.pk
    return None


def request_view(request: Any) -> RequestView:
    meta = request.META
    return RequestView(
        request,
        method=request.method or "GET",
        url=request.build_absolute_uri(),
        headers={key: value for key, value in request.headers.items()},
        cookies=request.COOKIES,
        client_ip=meta.get("REMOTE_ADDR"),
    )


class PersonyzeMiddleware:
    """Attaches ``request.personyze``, a :class:`~personyze.web.Visitor`.

    Without ``PERSONYZE_INJECT`` it never calls Personyze by itself: which pages
    are decision points, and what an action id means, are the application's to
    say. With it, every GET that accepts HTML is decided as it arrives, by its
    full URL - ``request.personyze.page`` is that decision - and its HTML
    response gets the content.
    """

    def __init__(self, get_response: Callable[[Any], Any]) -> None:
        from django.conf import settings

        self.get_response = get_response
        self.client = client_from_settings()
        cookie = getattr(settings, "PERSONYZE_COOKIE", None) or {}
        self.options = Options(
            identify=_setting(settings, "PERSONYZE_IDENTIFY") or _default_identify,
            inject=bool(getattr(settings, "PERSONYZE_INJECT", False)),
            document=_setting(settings, "PERSONYZE_DOCUMENT"),
            on_inject=_setting(settings, "PERSONYZE_ON_INJECT"),
            tracker=bool(getattr(settings, "PERSONYZE_TRACKER", False)),
            cookie=cookie if isinstance(cookie, CookieOptions) else CookieOptions(**cookie),
        )
        self.personalizer = Personalizer(self.client, self.options)

    def __call__(self, request: Any) -> Any:
        try:
            view = request_view(request)
            session = getattr(request, "session", None)
            if session is not None:
                visitor = self.personalizer.begin(
                    view,
                    session_load=lambda: _session_value(session),
                    session_save=lambda sid: session.__setitem__(DEFAULT_KEY_NAME, sid),
                )
            else:
                # Sessions are off, or SessionMiddleware is ordered after us: the
                # session goes into a cookie of its own. Never process memory,
                # which would re-bucket visitors at random across workers.
                logger.warning(
                    "PersonyzeMiddleware: no request.session; keeping the Personyze session in the %s cookie",
                    "_pz_sid",
                )
                visitor = self.personalizer.begin(view)
        except Exception as exc:
            self.personalizer._report(self.client, exc, "middleware", None)
            return self.get_response(request)
        setattr(request, REQUEST_ATTR, visitor)
        response = self.get_response(request)
        return self._finish(visitor, view, response)

    def _finish(self, visitor: Visitor, view: RequestView, response: Any) -> Any:
        try:
            if (
                visitor._page is not None
                and not getattr(response, "streaming", False)
                and is_personalizable(response.status_code, response.get("Content-Type"), response.get("Content-Encoding"))
            ):
                html = response.content.decode(response.charset or "utf-8")
                out = self.personalizer.transform(visitor, html, view)
                if out != html:
                    response.content = out.encode("utf-8")
                    if response.has_header("Content-Length"):
                        response["Content-Length"] = str(len(response.content))
                    if response.has_header("ETag"):
                        del response["ETag"]
            cookie = self.options.cookie
            for name, value in visitor.finish().items():
                response.set_cookie(name, encode_cookie(value), **cookie.kwargs_for(name, value))
        except Exception as exc:
            self.personalizer._report(self.client, exc, "inject", visitor.user_id)
        return response


def _session_value(session: Any) -> Optional[str]:
    value = session.get(DEFAULT_KEY_NAME)
    return value if isinstance(value, str) and value else None
