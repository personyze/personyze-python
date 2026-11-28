"""Handing the visit over to the Personyze tag (SPEC 10.1) - the parts every
framework integration shares: the visitor and session the tag holds in its
cookies, the account's snippet, and the ``window._S_T_SSR`` the tag takes the
server's answer from. A port of the Node SDK's ``handoff.ts``.

Why it exists: with the tag on the page as well, the server's decision must be
the tag's page view, or every page is logged twice and its actions decided
twice. The server logs the page as the tag would (``handoff`` in the request),
and the page carries the answer for the tag (``_S_T_SSR``), which takes it
instead of asking again.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from typing import Any, Callable, Dict, Mapping, NamedTuple, Optional
from urllib.parse import unquote

from .sessions import _JS_SPACE, is_session_expired, session_user, visitor_of
from .visitor_ids import parse_visitor_id

__all__ = [
    "TAG_COOKIE_USER",
    "TAG_COOKIE_SESSION",
    "SNIPPET_TTL_SECONDS",
    "TagIdentity",
    "SnippetCache",
    "tag_identity",
    "choose_session",
    "ssr_data",
    "ssr_js",
    "ssr_script",
    "into_head",
    "plain_ip",
]

#: The Personyze tag's own visitor and session cookies (stat-track-lib ``make_id``).
TAG_COOKIE_USER = "stat_track_u_id"
TAG_COOKIE_SESSION = "_stat_track_s_id"

#: The snippet changes when the account's domain list does; an hour is plenty fresh.
SNIPPET_TTL_SECONDS = 60 * 60

# Up to 19 digits and a sign: the tag mints 64-bit visitors where the account
# does. Read as ten digits at most, such a visitor was no visitor here - the
# integration minted one of its own and handed THAT to the tag, one person split
# in two (SPEC 10.1).
_RE_TAG_UID = re.compile(r"-?\d{1,19}", re.ASCII)
_RE_JS_DECIMAL = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)
_RE_HEAD = re.compile(r"<head\b[^>]*>", re.I)
_RE_HTML = re.compile(r"<html\b[^>]*>", re.I)
_RE_SCRIPT_CLOSE = re.compile(r"</(script)", re.I)
_RE_MAPPED_IPV4 = re.compile(r"^::ffff:(?=\d{1,3}(?:\.\d{1,3}){3}$)", re.I | re.ASCII)


class TagIdentity(NamedTuple):
    """The visitor the tag knows, and its session as an SDK session string.

    ``uid`` is Personyze's visitor id as its canonical decimal, at any width: the
    integration sends it as ``pz_visitor_id``, never as ``user_id`` (which would
    hash a 64-bit id to somebody else).
    """

    uid: Optional[str] = None
    session: Optional[str] = None


def tag_identity(cookie: Callable[[str], Optional[str]]) -> TagIdentity:
    """The visitor and session the tag holds in its cookies.

    The tag writes each cookie as one URL-encoded ``k=v&k=v`` (each part encoded
    again). Its session start ``_si`` is on the server's clock, as field 0 of an
    SDK session string is, so the tag's session can be continued; the visit id is
    not in its cookies and is never needed here - a handoff always carries a
    Navigate, which opens a visit of its own.

    ``cookie`` reads one cookie's value, already decoded once, as every framework
    hands them out (``request.cookies.get``, ``request.COOKIES.get``).
    """
    user = _parse_tag_cookie(cookie(TAG_COOKIE_USER))
    session = _parse_tag_cookie(cookie(TAG_COOKIE_SESSION))
    raw = user.get("uid", "")
    uid = parse_visitor_id(raw) if _RE_TAG_UID.fullmatch(raw) else None
    if uid is None:
        return TagIdentity()
    si = _js_int32(session.get("_si"))
    st = _js_int32(user.get("st")) or 1
    ls = _js_int32(user.get("ls")) or si
    if si <= 0:
        return TagIdentity(uid=uid)
    return TagIdentity(
        uid=uid,
        session="{0} {1} 1 {2} {3} 0 {4} {5}".format(si, uid, st, ls, session.get("_bh", ""), 1 if user.get("hs") == "1" else 0),
    )


def _parse_tag_cookie(value: Optional[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for pair in (value or "").split("&"):
        eq = pair.find("=")
        if eq > 0:
            # unquote() never raises; a malformed escape stays as it is.
            out[unquote(pair[:eq])] = unquote(pair[eq + 1 :])
    return out


def _js_int32(value: Optional[str]) -> int:
    """``Number(value) | 0``: the tag cookie's numbers as the Node port reads them."""
    if value is None:
        return 0
    text = value.strip(_JS_SPACE)
    if not text:
        return 0
    if not _RE_JS_DECIMAL.fullmatch(text):
        return 0
    number = float(text)
    if number != number or number in (float("inf"), float("-inf")):
        return 0
    n = int(number) & 0xFFFFFFFF
    return n - 0x100000000 if n & 0x80000000 else n


def choose_session(stored: Optional[str], user_id: Any, tag: Optional[TagIdentity]) -> Optional[str]:
    """Which session this visitor's next call continues, with the tag on the page.

    Ours, if it is this visitor's and alive. Otherwise the session the tag is in,
    so a visitor arriving from pages only the tag saw stays in that session
    rather than starting another. A session of some other visitor - the tag's id
    took over - is no session at all for this one: the server reads the visitor
    out of it.

    "This visitor's" is decided as the server decides it: field 1 of the session
    against the visitor the server makes of the request - an
    :class:`~personyze.AnonymousId`'s own id, exactly, or the id it makes of your
    own (a string id is a CRC32). The Node port compares the text, which never
    matches a non-numeric id. The tag's ``uid`` is Personyze's id, compared as
    it is: hashed as a ``user_id`` it named nobody past 32 bits.
    """
    wanted = visitor_of(user_id)
    mine = bool(stored) and wanted is not None and session_user(stored) == wanted
    if mine and not is_session_expired(stored):
        return stored
    tag_session = None
    tag_uid = parse_visitor_id(tag.uid) if tag is not None else None
    if tag_uid is not None and wanted is not None and int(tag_uid) == wanted:
        tag_session = tag.session  # type: ignore[union-attr]
    if tag_session and not is_session_expired(tag_session):
        return tag_session
    return stored if mine else None


def ssr_data(handoff: Mapping[str, Any], url: Optional[str] = None, nav: Optional[int] = None) -> Dict[str, Any]:
    """What ``window._S_T_SSR`` holds besides ``run``, which stat-track-lib's
    ``ssr_init()`` reads. ``url`` and ``nav`` are for client-side navigations
    (SPEC 10.2); a server-rendered page needs neither.

    ``uid`` goes as the answer gave it: text in protocol 2, which the tag reads
    at any width - a JSON number past 2^53 would be another visitor by the time
    the tag had it.
    """
    data: Dict[str, Any] = {"v": 1}
    for key in ("sr", "uid", "st", "ls", "si", "now", "bh", "hs"):
        data[key] = handoff.get(key)
    if url is not None:
        data["url"] = url
    if nav:
        data["nav"] = nav
    return data


def ssr_js(handoff: Mapping[str, Any], url: Optional[str] = None, nav: Optional[int] = None) -> str:
    """``window._S_T_SSR``, as a script's text. ``run`` is the server's answer to
    the page view, as it would have arrived from the tag's own request.

    Inline in the page, so nothing in it may close the script element:
    ``</script`` and ``<!--`` are escaped where they occur, which only ever
    happens inside string literals (the answer is generated JS around JSON - an
    action's per-visitor HTML, say), where ``<\\/`` still reads ``</``.
    """
    data = json.dumps(ssr_data(handoff, url, nav), ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003C")
    js = _RE_SCRIPT_CLOSE.sub(lambda m: "<\\/" + m.group(1), str(handoff.get("js") or "")).replace("<!--", "<\\!--")
    return "window._S_T_SSR={0};window._S_T_SSR.run=function(){{\n{1}\n}};".format(data, js)


def ssr_script(handoff: Mapping[str, Any]) -> str:
    return "<script>{0}</script>".format(ssr_js(handoff))


def into_head(html: str, insert: str) -> str:
    """``insert`` at the very start of ``<head>``, so ``_S_T_SSR`` exists before
    any copy of the tag can run - the site's own snippet included, which the
    ``window._S_T ||`` guard in each makes the one copy. Without a ``<head>``,
    just inside ``<html>``; without that, at the top.
    """
    m = _RE_HEAD.search(html) or _RE_HTML.search(html)
    at = m.end() if m else 0
    return html[:at] + insert + html[at:]


def plain_ip(ip: str) -> str:
    """An IPv4 address as the tag's own requests carry it.

    A server listening on IPv6 and IPv4 at once reports every IPv4 visitor as
    ``::ffff:1.2.3.4``. Personyze compares addresses as written, so the mapped
    form would be another visitor's address than the one the tag's events come
    from: the account's testing IPs would not match it (SPEC 10.1, the Node
    port's ``plainIp``). A real IPv6 address is left as it is.
    """
    return _RE_MAPPED_IPV4.sub("", ip)


class SnippetCache:
    """The account's tag snippet (``GET /rest/tracker_code``), fetched once an hour.

    A failed fetch is not cached - the next page asks again - and its error
    reaches the caller. Concurrent first requests share one fetch: threads wait
    for it, coroutines await it.
    """

    def __init__(self, ttl: float = SNIPPET_TTL_SECONDS, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl
        self._clock = clock
        self._code = ""
        self._at = 0.0
        self._lock = threading.Lock()
        self._fetching = threading.Lock()
        self._pending: Optional["asyncio.Future[str]"] = None

    def _fresh(self) -> Optional[str]:
        with self._lock:
            if self._code and self._clock() - self._at < self._ttl:
                return self._code
        return None

    def _store(self, code: str) -> str:
        with self._lock:
            self._code = code
            self._at = self._clock()
        return code

    def get(self, client: Any) -> str:
        """The snippet, through a sync ``Client``. Raises what ``tracker_code()`` raises."""
        code = self._fresh()
        if code is not None:
            return code
        with self._fetching:
            # Another thread may have fetched it while this one waited.
            code = self._fresh()
            if code is not None:
                return code
            return self._store(client.tracker_code())

    async def aget(self, client: Any) -> str:
        """The snippet, through an ``AsyncClient``."""
        code = self._fresh()
        if code is not None:
            return code
        loop = asyncio.get_running_loop()
        pending = self._pending
        if pending is None or pending.done() or pending.get_loop() is not loop:
            pending = loop.create_task(self._afetch(client))
            self._pending = pending
        return await asyncio.shield(pending)

    async def _afetch(self, client: Any) -> str:
        try:
            return self._store(await client.tracker_code())
        finally:
            self._pending = None
