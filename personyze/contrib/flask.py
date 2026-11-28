"""Flask extension: the visitor on every request, the session in Flask's session.

::

    from flask import Flask
    from personyze.contrib.flask import Personyze

    app = Flask(__name__)
    app.secret_key = os.environ["SECRET_KEY"]          # Flask sessions need this
    app.config["PERSONYZE_API_KEY"] = os.environ["PERSONYZE_API_KEY"]
    personyze = Personyze(app, identify=lambda request: current_user.get_id())

    @app.route("/checkout")
    def checkout():
        decisions = personyze.visitor.decide("urn:personyze:doc:checkout")
        if decisions.has(88):
            personyze.visitor.report_executed(88)
        ...

``personyze.visitor`` (also ``flask.g.personyze``) is a
:class:`~personyze.web.Visitor` bound to this request's visitor: the id
``identify`` returns, else an anonymous one in the ``_pz_uid`` cookie. Its
session lives in Flask's session; without a ``secret_key``, in a ``_pz_sid``
cookie of its own.

``inject=True`` (or ``PERSONYZE_INJECT``) puts the decided actions' content into
every HTML page's placeholders - each GET that accepts HTML is decided as it
arrives, while the view renders - and ``tracker=True`` (``PERSONYZE_TRACKER``)
the Personyze tag too.

``personyze.client`` is the plain client, its session in Flask's session, for
code outside a request's visitor.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional, Union

from ..client import DEFAULT_BASE_URL, DEFAULT_TIMEOUT, MAX_RETRIES, Client
from ..errors import ConfigurationError
from ..sessions import DEFAULT_KEY_NAME, FlaskSessionStore
from ..web import CookieOptions, Options, Personalizer, RequestView, Visitor, encode_cookie, is_personalizable

__all__ = ["Personyze", "EXTENSION_NAME", "G_ATTR"]

#: Key under which the client is registered in ``app.extensions``.
EXTENSION_NAME = "personyze"

#: ``flask.g`` attribute holding the request's visitor.
G_ATTR = "personyze"


class _State:
    def __init__(self, client: Client, personalizer: Personalizer, flask_session: bool) -> None:
        self.client = client
        self.personalizer = personalizer
        self.flask_session = flask_session


class Personyze:
    """Standard Flask extension shape: ``Personyze(app)`` or ``init_app(app)`` later.

    Config keys: ``PERSONYZE_API_KEY`` (required unless ``client`` is given),
    ``PERSONYZE_BASE_URL``, ``PERSONYZE_TIMEOUT``, ``PERSONYZE_RETRIES``,
    ``PERSONYZE_INJECT``, ``PERSONYZE_TRACKER``, ``PERSONYZE_COOKIE`` (a dict of
    :class:`~personyze.web.CookieOptions` fields). The keyword arguments win
    over the config; ``client`` is a configured :class:`~personyze.Client` to use
    instead of one built from the config (a custom transport, say).
    """

    def __init__(
        self,
        app: Optional[Any] = None,
        *,
        on_error: Optional[Any] = None,
        session_key: str = DEFAULT_KEY_NAME,
        identify: Optional[Callable[[Any], Any]] = None,
        inject: Optional[bool] = None,
        document: Optional[Callable[[Any], Optional[str]]] = None,
        on_inject: Optional[Callable[[Dict[str, Any], Any], Any]] = None,
        tracker: Optional[bool] = None,
        cookie: Union[CookieOptions, Dict[str, Any], None] = None,
        client: Optional[Client] = None,
    ) -> None:
        self.prebuilt = client
        self.on_error = on_error
        self.session_key = session_key
        self.identify = identify
        self.inject = inject
        self.document = document
        self.on_inject = on_inject
        self.tracker = tracker
        self.cookie = cookie
        self._client: Optional[Client] = None
        self._state: Optional[_State] = None
        if app is not None:
            self.init_app(app)

    def init_app(self, app: Any) -> Client:
        """Build the client for ``app``, register it, and hook its requests.

        Registering per app is what makes the app-factory pattern work: two apps
        with different keys get different clients, and :attr:`client` picks the
        one belonging to the request being served.
        """
        if self.prebuilt is not None:
            client = self.prebuilt.with_session_store(FlaskSessionStore(name=self.session_key))
        else:
            api_key = app.config.get("PERSONYZE_API_KEY")
            if not api_key:
                raise ConfigurationError("app.config['PERSONYZE_API_KEY'] is not set")
            client = Client(
                api_key,
                base_url=app.config.get("PERSONYZE_BASE_URL", DEFAULT_BASE_URL),
                timeout=app.config.get("PERSONYZE_TIMEOUT", DEFAULT_TIMEOUT),
                retries=app.config.get("PERSONYZE_RETRIES", MAX_RETRIES),
                session_store=FlaskSessionStore(name=self.session_key),
                on_error=self.on_error,
            )
        cookie = self.cookie if self.cookie is not None else app.config.get("PERSONYZE_COOKIE") or {}
        options = Options(
            identify=self.identify,
            inject=bool(self.inject if self.inject is not None else app.config.get("PERSONYZE_INJECT", False)),
            document=self.document,
            on_inject=self.on_inject,
            tracker=bool(self.tracker if self.tracker is not None else app.config.get("PERSONYZE_TRACKER", False)),
            cookie=cookie if isinstance(cookie, CookieOptions) else CookieOptions(**cookie),
        )
        app.extensions = getattr(app, "extensions", {})
        app.extensions[EXTENSION_NAME] = client
        self._client = client
        state = _State(client, Personalizer(client, options), flask_session=bool(getattr(app, "secret_key", None)))
        self._state = state
        app.extensions[EXTENSION_NAME + ".state"] = state
        if hasattr(app, "before_request"):
            app.before_request(lambda: self._begin(state))
            app.after_request(lambda response: self._finish(state, response))
        return client

    @property
    def client(self) -> Client:
        """The client for the app currently handling this request.

        Falls back to the one from the most recent :meth:`init_app` when called
        outside a request context (a CLI command, a startup check).
        """
        try:
            from flask import current_app  # lazy: keeps `import personyze` Flask-free

            if current_app:
                client = current_app.extensions.get(EXTENSION_NAME)
                if client is not None:
                    return client
        except (ImportError, RuntimeError):
            # No Flask, or no application context. Fall through to the instance.
            pass
        if self._client is None:
            raise ConfigurationError("Personyze extension is not initialised; call init_app(app)")
        return self._client

    @property
    def visitor(self) -> Visitor:
        """The visitor of the request being served (``flask.g.personyze``)."""
        from flask import g

        visitor = getattr(g, G_ATTR, None)
        if visitor is None:
            raise ConfigurationError("no Personyze visitor: not inside a request, or the extension is not initialised")
        return visitor

    # -- per request -------------------------------------------------------

    def _begin(self, state: _State) -> None:
        from flask import g, request, session

        view = RequestView(
            request,
            method=request.method,
            url=request.url,
            headers=dict(request.headers.items()),
            cookies=request.cookies,
            client_ip=request.remote_addr,
        )
        try:
            if state.flask_session:
                # The object itself, not the `flask.session` proxy: the page's
                # decision is made on a pool thread, where the proxy resolves to
                # no request at all ("Working outside of request context").
                current = session._get_current_object()
                visitor = state.personalizer.begin(
                    view,
                    session_load=lambda: _session_value(current, self.session_key),
                    session_save=lambda sid: current.__setitem__(self.session_key, sid),
                )
            else:
                visitor = state.personalizer.begin(view)
        except Exception as exc:
            state.personalizer._report(state.client, exc, "middleware", None)
            return
        setattr(g, G_ATTR, visitor)
        g.personyze_view = view

    def _finish(self, state: _State, response: Any) -> Any:
        from flask import g

        visitor: Optional[Visitor] = getattr(g, G_ATTR, None)
        if visitor is None:
            return response
        try:
            if (
                visitor._page is not None
                and not response.is_streamed
                and not response.direct_passthrough
                and is_personalizable(response.status_code, response.headers.get("Content-Type"), response.headers.get("Content-Encoding"))
            ):
                html = response.get_data(as_text=True)
                out = state.personalizer.transform(visitor, html, g.personyze_view)
                if out != html:
                    response.set_data(out)
                    response.headers.pop("ETag", None)
            cookie = state.personalizer.options.cookie
            for name, value in visitor.finish().items():
                response.set_cookie(name, encode_cookie(value), **cookie.kwargs_for(name, value))
        except Exception as exc:
            state.personalizer._report(state.client, exc, "inject", visitor.user_id)
        return response


def _session_value(session: Any, key: str) -> Optional[str]:
    value = session.get(key)
    return value if isinstance(value, str) and value else None
