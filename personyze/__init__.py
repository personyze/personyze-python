"""Personyze server-side SDK — personalization and A/B decisions from your own code.

    from personyze import Client

    client = Client("YOUR_API_KEY")
    decisions = client.decide(user_id=123456, document="urn:personyze:doc:checkout")
    if decisions.has(88):
        client.report_executed(123456, 88)   # without this, the arm shows no traffic

Two rules carry most of the design (see :doc:`SPEC <../SPEC>`):

* **Fail open.** A decision call must never take down the page it personalizes,
  so timeouts, connection failures and 5xx return an empty result and report
  through ``on_error``. Configuration errors — bad key, plain http, malformed
  input — still raise, because retrying will not fix them and hiding them leaves
  you serving default content forever.
* **Keep the session.** ``session_id`` is the conversation, and losing it can
  re-bucket a user into the other A/B arm. Store it next to your own session
  state, not in process memory. The SDK also *computes* whether a request opens
  a new session (:func:`~personyze.sessions.is_session_expired`) rather than
  asking for one every time — ``new_session: true`` next to a live session means
  "start a new one", not "recover if stale".

Since 1.1 it speaks protocol 2 of the endpoint (:mod:`personyze.visitor_ids`):
``user_id`` is your own id for a visitor, and a visitor you have none for is an
:class:`AnonymousId` - Personyze's own visitor id, 64 bits wide on an account
that mints them.

The package has no required dependencies; Django and Flask support lives in
:mod:`personyze.contrib` and imports those frameworks lazily.
"""

# The one place the version is written: pyproject.toml reads it from here
# ([tool.hatch.version]). It used to be written twice, and the copy here said
# 0.1.0 while the package was 1.0.0 - so every request's User-Agent was wrong.
__version__ = "1.1.0"

from .client import CONTEXT_FIELDS, DEFAULT_BASE_URL, DEFAULT_TIMEOUT, MAX_RETRIES, Client  # noqa: E402
from .aio import AsyncClient, AsyncPooledTransport, default_async_transport  # noqa: E402
from .decisions import Decisions  # noqa: E402
from .errors import (  # noqa: E402
    AuthError,
    BadRequestError,
    ConfigurationError,
    EventsNotLoggedError,
    PersonyzeError,
    ThrottledError,
    TransportError,
)
from .sessions import (  # noqa: E402
    SESSION_EXPIRY_MARGIN_SECONDS,
    SESSION_TTL_SECONDS,
    CookieSessionStore,
    DjangoSessionStore,
    FlaskSessionStore,
    MemorySessionStore,
    SessionStore,
    is_session_expired,
    server_user_id,
    session_start_time,
    session_user,
    visitor_of,
)
from .transport import (  # noqa: E402
    HttpRequest,
    HttpResponse,
    PooledTransport,
    Transport,
    default_transport,
    urllib_transport,
)
from .visitor_ids import (  # noqa: E402
    PROTOCOL,
    AnonymousId,
    mint_visitor_id,
    parse_visitor_id,
    visitor_id_from_bytes,
)

__all__ = [
    "Client",
    "AsyncClient",
    "AnonymousId",
    "Decisions",
    "PersonyzeError",
    "ConfigurationError",
    "TransportError",
    "ThrottledError",
    "AuthError",
    "BadRequestError",
    "EventsNotLoggedError",
    "SessionStore",
    "MemorySessionStore",
    "CookieSessionStore",
    "DjangoSessionStore",
    "FlaskSessionStore",
    "is_session_expired",
    "session_start_time",
    "session_user",
    "server_user_id",
    "visitor_of",
    "mint_visitor_id",
    "parse_visitor_id",
    "visitor_id_from_bytes",
    "PROTOCOL",
    "SESSION_TTL_SECONDS",
    "SESSION_EXPIRY_MARGIN_SECONDS",
    "HttpRequest",
    "HttpResponse",
    "Transport",
    "PooledTransport",
    "AsyncPooledTransport",
    "default_transport",
    "default_async_transport",
    "urllib_transport",
    "CONTEXT_FIELDS",
    "DEFAULT_BASE_URL",
    "DEFAULT_TIMEOUT",
    "MAX_RETRIES",
    "__version__",
]
