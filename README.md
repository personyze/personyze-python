# Personyze — Python server-side SDK

Ask Personyze what a visitor should see, from your own server. Same decision
engine as the browser tag, reachable over HTTP, so you can personalize a server
render, an API response, a ranking, an email pipeline or a kiosk — and A/B test
changes that never touch the DOM. Or let the SDK put the content into your pages
itself, where the tag would have put it.

Python 3.9+. **No required dependencies** — standard library only, so this
cannot drag a version conflict into your checkout path.

## Install

```bash
pip install personyze
```

## Quickstart

```python
from personyze import Client

client = Client("YOUR_API_KEY")
decisions = client.decide(user_id=123456, document="urn:personyze:doc:checkout")
if decisions.has(88):
    client.report_executed(123456, 88)      # <- without this, the arm shows no traffic
```

> **The `report_executed` line is not optional.** An action that is never
> reported `executed` looks like it never ran: its A/B arm has no denominator, so
> it shows zero traffic, no conversion rate, and the test never concludes. If you
> take one thing from this README, take that.

In a web app, use the integration for your framework instead — it knows who the
visitor is and keeps their session, and can put the content into your pages for
you:

| Framework | Integration |
| --- | --- |
| Django | [`personyze.contrib.django.PersonyzeMiddleware`](#django) |
| Flask | [`personyze.contrib.flask.Personyze`](#flask) |
| FastAPI, Starlette, any ASGI app | [`personyze.contrib.asgi.PersonyzeASGI`](#fastapi-starlette-and-any-asgi-app) |
| Any WSGI app | [`personyze.contrib.wsgi.PersonyzeWSGI`](#any-wsgi-app) |

## What's new in 1.1: protocol 2, 64-bit visitor ids

Personyze's visitor ids are 64-bit numbers on an account that mints them (the
tag mints them there too). Version 1.1 speaks protocol 2 of the endpoint, which
carries them exactly:

* **A visitor you have no id for — a guest — is an [`AnonymousId`](#guests-anonymousid)**,
  Personyze's own visitor id, sent as `pz_visitor_id` (text, at any width). Your
  own ids still go as `user_id`, coerced exactly as before: nothing changes for a
  logged-in visitor.
* New guests are minted at the width the account uses (`id_bits` in each answer),
  and when the server answers with another id for a guest — a new 32-bit id
  minted again at 64 bits — the client adopts it together with the session it
  came with.
* With `tracker`, the tag's 64-bit visitor is continued, not split: its cookie's
  `uid` is read at any width, and `handoff.uid` is text.
* Session field 1 and every visitor id are read as up to 19 digits and a sign,
  as exact integers — never through a float, which holds 53 bits.

**1.1 needs a Personyze server that speaks protocol 2** (app-service since
November 2026; `app.personyze.com` does). An older server ignores
`pz_visitor_id` and answers each guest's request as a new random visitor. As a
safety net only, the client then takes the visitor out of field 1 of the
answer's session, so a guest still keeps one visitor and one session.

Changes you may notice:

* A guest's `visitor.user_id` in the framework integrations is an
  `AnonymousId`, not an `int`. It compares equal to its id's text and, as 1.0's
  `int` did, to that `int` while it fits in 32 bits; `int()` / `str()` convert
  it, and it pickles and copies. It is not hashable (key by `.id`) and not JSON
  (send `.id`); pass the object itself to client calls. It can still be set
  (`visitor.user_id = user.pk`), as in 1.0. `web.anonymous_id()` returns an
  `AnonymousId` too.
* The `_pz_uid` cookie is written once the guest's id is used, rather than on
  every first request, and a `_pz_new=1` cookie beside it says the id is still
  new. Neither is `HttpOnly` any more (1.0 set `_pz_uid` `HttpOnly`): a script
  on the page may have to rewrite them, and every web port now writes them the
  same way, so a site moving between ports on one domain is never left with a
  cookie it cannot write. Path, domain, max-age, `SameSite` and `Secure` are
  unchanged; the `_pz_sid` session cookie stays `HttpOnly`.
* A report, purchase or `track()` sent for a brand-new guest *before* its first
  `decide()` may come back failed with `EventsNotLoggedError` (see
  [Fail open](#fail-open)).

> **Downgrading splits.** Going back from 1.1 to 1.0 loses every 64-bit visitor
> the site holds: 1.0 reads ten digits at most, so it mints a new visitor in
> place of each. The same happens while a rolling deploy has both versions
> serving one site: a guest whose `_pz_uid` cookie 1.1 wrote at 64 bits is a
> new visitor on every 1.0 host. Upgrade the integrations that share a site's
> cookies (Node's and this one) together, keep a deploy's mixed window short,
> and do not roll back past 1.1.

## The model in four sentences

* One endpoint (`POST /rest/tracker-v1`) does everything: you send what the user
  just did, you get back what should happen next.
* `decide()` always sends a `Navigate`, because Personyze will not execute the
  same action twice on the same "page" and only returns new actions when it sees
  one.
* Action ids are the contract. Action 88 means whatever your code decides it
  means — "free shipping banner", "ranking algorithm B" — and `data` carries
  content when the action has any.
* `session_id` is the conversation. The SDK stores it for you through a
  `SessionStore`; the framework integrations pick the right one.

## Server-side A/B test, end to end

Create the test in the Personyze panel and give each arm an action id. **Do not
implement the split yourself** — Personyze assigns the arm and keeps the user in
it. If you bucket users too, the two systems disagree about who is in which arm
and every number downstream becomes fiction.

```python
HERO_A, HERO_B = 88, 89

def home(request):
    visitor = request.personyze                       # Django; see the integrations
    decisions = visitor.decide("urn:personyze:doc:home")
    arm = decisions.first_of([HERO_A, HERO_B])
    if arm is None:
        return render_default_hero()                  # control group, or the call failed
    visitor.report_executed(arm)
    return render_hero_a() if arm == HERO_A else render_hero_b()

def on_hero_click(request):
    request.personyze.report_engaged(HERO_B)          # Clicks criterion only

def on_order_placed(request, skus):
    for sku in skus:                                   # Products-purchased criterion
        request.personyze.report_purchase(sku, action_id=HERO_B, quantity=1)

def is_it_done_yet(condition_id):
    verdict = client.verdict(condition_id)
    return verdict["has_winner"] or verdict["message"]   # message says what is missing
```

### Which signal feeds which winner criterion

Reporting the wrong one is the most common way an arm looks like it produced
nothing.

| Criterion | Send |
| --- | --- |
| Clicks | `report_engaged(action_id)` → `["action status", id, "target"]` |
| Products purchased | `report_purchase(sku, action_id=id)` → `["Product Purchased", "SKU", "action_id", id]` |
| Goal event | whatever fires that goal in your account |
| Bounce rate | nothing extra — it follows from the `Navigate` |

`target` drives **Clicks and only Clicks**. It will not move a purchase-scored
test. In every case also send `executed`, or the arm has no denominator.

## The client

```python
Client(
    api_key,
    *,
    base_url="https://app.personyze.com",
    timeout=1.0,                  # seconds, the whole call
    retries=1,
    session_store=MemorySessionStore(),
    on_error=None,                # default: logging.getLogger("personyze").warning
    raise_config_errors=True,
    transport=None,               # default: the shared PooledTransport
)
```

| Call | What it does |
| --- | --- |
| `decide(user_id, document, *, commands=None, new_session=None, handoff=None, **context)` | One round trip with a `Navigate`. Returns `Decisions`. Fails open. |
| `report_executed(user_id, action_id)` | You rendered it. **Required for A/B results.** |
| `report_engaged(user_id, action_id)` | They engaged — the **Clicks** criterion, and only that one. |
| `report_closed(user_id, action_id)` | They dismissed it. |
| `report_purchase(user_id, sku, *, action_id=None, quantity=None)` | A purchase, attributed to the action that led to it. |
| `set_profile(user_id, fields)` | Write profile fields. |
| `track(user_id, commands)` | Raw commands, no `Navigate`. The escape hatch. No commands, no request. |
| `verdict(condition_id)` | `GET /rest/ab_test` — who is winning. Read-only, no session. **Raises** on failure. |
| `actions(ids)`, `placeholders(ids)`, `tracker_code()` | Action content, placeholder definitions, the tag snippet — what injection places with. Not per visitor; cache them by `cache_version`. Raise on failure. |
| `anonymous_id()` | A new guest — an `AnonymousId` minted at the width the account uses. |
| `id_bits` | 32 or 64: that width, as the last answer said (32 until one has). |

`user_id` is your own id for the visitor — your user id, a hash of an email —
stable and reproducible next time; or, for a visitor you have none for, an
[`AnonymousId`](#guests-anonymousid). Your own id is sent as `user_id` and keyed
exactly as protocol 1 keyed it: a whole number within 32 bits is used as it is,
anything else is hashed by the server to a 32-bit integer (CRC32 of its text) —
the same text always gives the same visitor, but two different ones can collide,
so prefer an integer you control. An `int` goes as a JSON number, which the server
reads as a double: past 2^53 two ids can round to the same visitor, so pass ids
that long (a snowflake, a 64-bit key) as text. `None` or empty text is refused:
the server mints a random visitor for a missing id, and a store keyed by user id
then made every guest one visitor.

### Guests: `AnonymousId`

A visitor with no id of yours is Personyze's own visitor id — 64 bits on an
account that mints them — sent as `pz_visitor_id`. The framework integrations do
all of this for you, in the `_pz_uid` cookie. With the plain client:

```python
from personyze import AnonymousId

kept = request.cookies.get("guest")
if kept:
    guest = AnonymousId(kept, new=request.cookies.get("guest_new") == "1")
else:
    guest = client.anonymous_id()
decisions = client.decide(guest, "urn:personyze:doc:home")
if decisions.has(88):
    client.report_executed(guest, 88)
# After the calls - the answer may have named another id - and with its "new" flag:
response.set_cookie("guest", guest.id)
if guest.new:
    response.set_cookie("guest_new", "1")
else:
    response.delete_cookie("guest_new")
```

The server may answer with another id for the guest — a new id is minted again
at the width the account uses, and an id the account does not take is replaced
— and then that one is the visitor. The client adopts it into the same object
(`guest.id` changes) and saves the answer's session under it in the same step,
so the next call with `guest` sends both. **Keep `guest.id` after the calls of a
request, together with the session**: kept apart, the next request sends the old
id beside the new session, the server throws the session away, and every request
becomes a new visitor.

`client.anonymous_id()` mints at `client.id_bits` — the width the last answer
said, remembered per client and shared with every `with_session_store()` copy —
and marks the id new (`pz_visitor_new`) until an answer names it. Keep `new`
beside the id while it is True: an id whose first call got no answer (a
timeout, a 5xx) may already have been given another by the server, which gives
it the same one again only while it is sent as new — sent as a returning
visitor, it would be split from its first page. `AnonymousId(text)` is an id you
kept, not new unless you say `new=True`. Never pass a guest's id as a plain
`str` or `int`: that is your own id, hashed to 32 bits — a 64-bit id would
become somebody else.

Calls made at the same time for one new guest — two threads, `asyncio.gather` —
are held until the first is answered, and then go with the id and session it
named. The wait comes out of the call's own `timeout`, which still covers the
whole call.

`**context` accepts the documented request fields — `languages`, `time_zone`,
`screen`, `os`, `platform`, `device_type`, `noti_enabled`, `past_sessions` — and
rejects anything else, so a typo raises instead of being silently ignored by the
server. `extra={...}` sends fields this version does not model yet. The
integrations fill `languages` and `device_type` from the request.

Batch events into the call that asks for the decision instead of chattering:

```python
decisions = client.decide(user.id, "urn:personyze:doc:cart",
                          commands=[["Product Added to cart", "SKU-1"]])
```

### `Decisions`

```python
decisions.has(88)            # the A/B branch
decisions.first_of([88, 89]) # which arm, or None
bool(decisions)              # True iff there is something to render
for action in decisions:     # iterates over actions
    action["id"], action.get("data")
decisions.data_for(88)       # one action's per-visitor content
decisions.failed             # the call failed, and this is the empty result it failed open with
decisions.error              # ...and why
decisions.actions            # verbatim, as the wire sent them
decisions.conditions, decisions.dismiss_actions, decisions.action_ids
decisions.session_id, decisions.cache_version
decisions.pz_visitor_id      # the visitor recorded, as text (already adopted into an AnonymousId)
decisions.id_bits            # 32 or 64: the width the next guest is minted at
decisions.raw                # everything, unreshaped
```

A failed call and "nothing matched" take the same branch — `has()` is False — on
purpose: the page renders its default either way. `failed` is there when you want
to tell them apart, on a status page or to skip the reports that would follow.

Field names are the wire's, deliberately: an SDK that renames `dismiss_actions`
makes the [wiki](https://personyze.com/wiki/guide:server-side) wrong for its own
users.

### `AsyncClient`

The same client for `asyncio` — FastAPI, Starlette, Django's async views. Same
constructor, same rules; every call is a coroutine:

```python
from personyze import AsyncClient

personyze = AsyncClient(os.environ["PERSONYZE_API_KEY"], session_store=store)
decisions = await personyze.decide(user_id, "urn:personyze:doc:checkout")
```

Don't call the synchronous `Client` from async code: it blocks the event loop,
and with it every other request on it, for the whole round trip. Session stores
may have `async` `load`/`save`; `on_error` may be a coroutine function.

### `base_url`

`/rest` is served on `app.personyze.com`, `api.personyze.com`,
`counter*.personyze.com` and `segment.personyze.com` — **not** on
`personyze.com` or `qa.personyze.com`, which are the marketing site and answer
301/404. Override for a white label or a test environment. `http://` is refused
at construction: the API key is account-wide read/write and does not go over
clear text.

## Fail open

A personalization call must never take down the page it personalizes.

| Situation | `decide()` / `track()` / `report_*()` | `verdict()`, `actions()` ... |
| --- | --- | --- |
| Timeout, connection error, 5xx | empty `Decisions` (`failed`), `on_error` fires | raises `TransportError` |
| 429 — tracking paused on the account, or rate limited | empty `Decisions` (`failed`), `on_error` fires, **not retried** | raises `ThrottledError` |
| 200 with an unparseable body | empty `Decisions` (`failed`), `on_error` fires | raises |
| 400 or another 4xx | raises `BadRequestError` (also `on_error`) | raises |
| 401 bad key | raises `AuthError` (also `on_error`) | raises |

Reads fail open, writes fail loud. A transient failure is weather — render your
default. A 400 or a 401 is a bug in the integration, and swallowing it gives you
a site that serves default content forever and looks perfectly healthy. Set
`raise_config_errors=False` if you really want those swallowed too. A 429 is a
state of the account — its plan's page-view allowance used up — not a bug, so it
fails open; it used to be a 400, and took every page down with it.

`on_error` is called for **every** failure of a decision or a report, including
the swallowed ones — a dropped conversion report is invisible in the results
rather than obviously broken, so it must not be silent. The exception carries
`.operation` (`"decide"`, `"report_executed"`, `"session"`, `"inject"` ...) and
`.user_id`. A callback that raises is caught and logged; it cannot break your
page.

**Events sent for a brand-new guest before its first `decide()`** may not be
logged. When the account mints another width, the server gives such a guest a
new id (which the client adopts) and drops events that have no page view to
belong to — answering 200 all the same. The call returns a failed `Decisions`
whose `error` is an `EventsNotLoggedError` (with `.commands`), and `on_error`
hears it. Send a new guest's events after a `Navigate`, i.e. after its first
`decide()`.

Exception hierarchy: `PersonyzeError` → `ConfigurationError` (also a
`ValueError`), `TransportError` → `ThrottledError`, `AuthError`,
`BadRequestError`, `EventsNotLoggedError` (reported, never raised).

**The API key never appears** in `repr(client)`, in log output, or in exception
text — including when the server echoes it back in an error body, which is
redacted to `***`.

### Timeout, retries and connections

`timeout` (default 1.0 s) covers the **whole call**, retry included — name
lookup, connect, TLS, headers and body. A socket timeout bounds each read, not
the call: a server that keeps sending a byte at a time never trips it (`urllib`
took 3.7 s with a 1 s budget), so the default transport shuts the connection
down at the deadline instead.

At most one retry, only for a connection error or 5xx, never for a 4xx (429
included), and only while enough of the budget survives to be worth it.
`retries` above 1 is clamped. A request that records something — a report, a
purchase, a `decide()` carrying events — is retried on a 5xx but **not** when no
answer came back at all: a timeout there is ambiguous, the endpoint is not
idempotent, and a double-counted conversion is worse than a missing one.

The default transport, `PooledTransport`, keeps its connections open between
calls (shared by every client in the process, and safe across threads and forked
workers): a median of 120 ms per `decide()` against 305 ms opening a connection
each time, from a server in Europe. It never sends a request twice: a kept
connection the server closed while idle is noticed before anything is written on
it, and any failure after a request is written is left to the retry rule above.

## Sessions

`session_id` is the whole state of the conversation. Send back the newest one
every time; lose it and Personyze starts a new session, which **can re-bucket the
user into the other A/B arm**.

### `new_session` is computed, not hard-coded

`new_session: true` sent alongside a **valid** session does not mean "recover if
stale". It means *start a new session*, and the server obeys — it zeroes the
session start time and increments the session counter. A client that sends it
every time opens a new session on **every request**: three calls come back with
session counters 1, 2, 3 instead of 1, 1, 1. Never sending it is the mirror
failure: a stale or corrupt `session_id` without it answers `400 Invalid
session_id`.

So the SDK decides per request, exactly as the Android and iOS SDKs do:

```python
new_session = forced_by_caller
           or no session stored
           or session_start_time(session_id) + 90 minutes <= now
           or the stored session is another visitor's
```

The start time is the **leading integer of the session string** — field 0.
Anything unparseable reads as `0`, i.e. long expired, so a corrupt stored session
heals itself on the next request instead of 400ing forever.

**A session belongs to one visitor.** Sent with a valid session, `user_id` is
ignored: the server reads the visitor out of field 1. A store that holds one
session per browser — Flask's, Django's, a cookie — would otherwise answer a user
who logs in after browsing anonymously as the anonymous visitor. The client
compares field 1, read exactly at up to 19 digits, with the visitor the request
names (`visitor_of()`: an `AnonymousId` itself, or what the server makes of your
own id, `server_user_id()`) and treats another visitor's session as absent.

`new_session` on `decide()` and `track()` is therefore a **force override**, not
a default:

| Value | Meaning |
| --- | --- |
| `None` (default) | Compute it. Correct for essentially every caller. |
| `True` | Force a new session even if the stored one is live. For when *your* app decided the visit is new (a logout, a fresh checkout) — not "to be safe". |
| `False` | Never ask for one, so a stale or corrupt stored id raises `400 Invalid session_id` instead of healing. |

The store is a two-method interface, keyed by `str(user_id)` — for an
`AnonymousId`, its id, and under the new one when an answer names another:

```python
class SessionStore:
    def load(self, key: str) -> str | None: ...
    def save(self, key: str, session_id: str) -> None: ...
```

| Store | Use it for |
| --- | --- |
| `MemorySessionStore()` | scripts, tests, one-shot jobs. **Single process only** — with several web workers, a user's session depends on which worker answered. |
| `CookieSessionStore(request.cookies, set_cookie)` | a stateless server, any framework. Build one per request: it remembers what it saved, so a later call in the request reads that, not the request's old cookie. |
| `DjangoSessionStore(request)` | Django — stores inside `request.session`. |
| `FlaskSessionStore()` | Flask — stores inside the signed-cookie session. |
| your own | Redis, a database. Two methods; may be `async` with `AsyncClient`. |

A store must return what it saved, within the request too. A cookie store that
re-read the request's cookie sent a `report_executed()` that followed a
`decide()` on a first visit with no session — and the tracker counted it as a new
visitor's new session, with a visit of its own.

## The framework integrations

Each one binds a visitor to the request — `request.personyze` in Django,
`personyze.visitor` in Flask, `request.state.personyze` in ASGI,
`environ["personyze"]` in WSGI:

```python
visitor.decide(document)             # the request's language and device sent along
visitor.report_executed(action_id)
visitor.report_engaged(action_id)
visitor.report_closed(action_id)
visitor.report_purchase(sku, action_id=..., quantity=...)
visitor.set_profile({"plan": "pro"})
visitor.track(commands)
visitor.page                         # with inject: this page's decision (async: await visitor.page())
visitor.user_id, visitor.client
```

Handlers never pass a user id around, and cannot pass the wrong one. **Who the
visitor is**: the id your `identify(request)` returns (Django: the logged-in
user's `pk` by default), else Personyze's own visitor id, an `AnonymousId` —
with `tracker`, the one the Personyze tag already gave this browser (read at any
width), else the one kept in the `_pz_uid` cookie, else a new one. When the
server answers with another id for the guest, the cookie gets that one, in the
same response as the session it came with. A guest's id is written to the cookie
once it is used — sent in a call, or read through `visitor.user_id` — so a guest
whose first call comes on a later page is minted then, at the account's width.
Give `identify` your real user id whenever you know it: the anonymous cookie is
per browser, so the same person on a phone and a laptop is two visitors with two
independent A/B assignments.

`visitor.user_id` is what every call for the visitor is made with: your id, or
the guest's `AnonymousId` (`str()` of it is the id). Pass that object, not its
text, to calls made straight on `visitor.client`. With `inject` it is read once
the page's decision is in, so its id is the one the answer named; an async
view cannot wait in a property, so `await visitor.page()` before keeping
`visitor.user_id.id` there. While the guest's id is new — minted here and not
yet named by an answer — a `_pz_new=1` cookie beside `_pz_uid` says so (the
Node and PHP integrations use the same one), and it is cleared once an answer
names the id.

**The session** lives in the framework's session (Django, Flask) or in a `_pz_sid`
cookie (ASGI, WSGI, or Flask without a `secret_key`). The cookie names are the
Node SDK's, so a site running both has one visitor. Cookies are `SameSite=Lax`
and `Secure`, and the session cookie `HttpOnly` — the visitor's `_pz_uid` and
`_pz_new` never are, as in every web port: a script on the page may have to
rewrite them. Pass `cookie={"secure": False}` for local development over plain
http, where Safari drops Secure cookies.

### Putting the content into the page: `inject`

With `inject`, the integration does what the browser tag does: it puts each
action's content into the placeholders you set up in the panel, before the page
leaves your server. No flash of default content, nothing for an ad blocker to
block, and no code per action.

Each GET that accepts HTML is decided as it arrives — named by its full URL, so
URL and page-group targeting work as on a tagged page — while your view renders.
When the view returns a 200 `text/html` page, the content goes into its
placeholders and each placed action is reported `executed`; don't report those
again yourself. If the view needs the same decision (to branch on an action id
as well), use `visitor.page`, not `decide()`: Personyze never executes an action
twice on one document, so a second `decide()` comes back empty.

Placement follows the tag's rules: order, `units_count_max`,
inside/before/after/replace, the style overrides. What can't be placed exactly as
the tag would place it is **skipped, never approximated**, and `on_inject` tells
you why:

- **templates** — content with `$class` elements or client-side `${…}`
  substitution, which includes the recommendations widgets: these need the tag's
  template engine in the browser (see `tracker` below);
- **popups and overlays** — actions with no placeholder;
- placeholders picked with the visual picker, written with the tag's own selector
  extensions, or pointing at a form field or table row;
- placeholders limited to some pages, or with a different place on different pages;
- selectors outside what the SDK matches: type, `#id`, `.class`, attributes,
  the four combinators, `:not()` and the structural pseudo-classes
  (`:nth-child()` and kin). That covers every real placeholder selector but about
  ten (`:has()`, mostly).

Anything going wrong — the decision, the content, the parse — sends the page
exactly as your view rendered it, and calls `on_error`. JSON, redirects, files and
compressed responses pass through untouched: mount the integration inside any
compression. The rest of the page is never re-serialized: content is spliced into
your HTML, and every byte outside a filled placeholder stays as you wrote it.

`document(request)` names the decision point yourself, or returns `None` to leave
a request alone; `on_inject(report, request)` hears what was placed where.

### With the Personyze tag on the page: `tracker`

Templates such as recommendation widgets, popups, and click and close reporting
need the tag in the browser. `tracker` puts it there and hands the visit over to
it (implies `inject`). The decision is made as the tag's own page view would be
— by the page's real URL, referrer, user agent and the visitor's IP (as your
framework reads it, so configure its proxy handling — never a raw
`X-Forwarded-For`). Everything that can be placed is placed server-side,
templates included, and marked; the tag adopts those elements where they stand,
instantiates the templates, reports `executed`, clicks and closes, and does what
only a browser can — popups, overlays, scripts — from the same decision. One page
view, nothing decided twice, nothing rendered twice.

The tag only runs on the domains listed for your account, so a page on
`localhost` gets the content but not the visit. If the snippet cannot be fetched,
the page gets plain `inject` instead.

### Django

```python
# settings.py
MIDDLEWARE = [
    "django.middleware.gzip.GZipMiddleware",          # if you compress: before (outside)
    ...,
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "personyze.contrib.django.PersonyzeMiddleware",   # after both
]

PERSONYZE_API_KEY = os.environ["PERSONYZE_API_KEY"]
# optional: PERSONYZE_BASE_URL, PERSONYZE_TIMEOUT, PERSONYZE_RETRIES,
# PERSONYZE_ON_ERROR, PERSONYZE_IDENTIFY, PERSONYZE_INJECT, PERSONYZE_DOCUMENT,
# PERSONYZE_ON_INJECT, PERSONYZE_TRACKER, PERSONYZE_COOKIE
```

```python
# views.py
def checkout(request):
    decisions = request.personyze.decide("urn:personyze:doc:checkout")
    if decisions.has(88):
        request.personyze.report_executed(88)
        return render(request, "checkout_b.html")
    return render(request, "checkout.html")
```

The callables among the settings may be given as dotted paths. Without
`request.session` the session goes into the `_pz_sid` cookie, with a warning —
never into process memory, which would re-bucket visitors at random. For async
views, run Django under ASGI and use `PersonyzeASGI`.

### Flask

```python
from flask import Flask
from personyze.contrib.flask import Personyze

app = Flask(__name__)
app.secret_key = os.environ["SECRET_KEY"]              # Flask sessions need this
app.config["PERSONYZE_API_KEY"] = os.environ["PERSONYZE_API_KEY"]
personyze = Personyze(app, identify=lambda request: current_user.get_id(), inject=True)

@app.route("/checkout")
def checkout():
    decisions = personyze.visitor.decide("urn:personyze:doc:checkout")
    if decisions.has(88):
        personyze.visitor.report_executed(88)
        return render_template("checkout_b.html")
    return render_template("checkout.html")
```

Config keys: `PERSONYZE_API_KEY`, `PERSONYZE_BASE_URL`, `PERSONYZE_TIMEOUT`,
`PERSONYZE_RETRIES`, `PERSONYZE_INJECT`, `PERSONYZE_TRACKER`, `PERSONYZE_COOKIE`;
the keyword arguments (`identify`, `inject`, `document`, `on_inject`, `tracker`,
`cookie`, `on_error`, `client`) win. `personyze.client` is the plain client for
code outside a request. With the app-factory pattern the client is registered in
`app.extensions["personyze"]`.

### FastAPI, Starlette and any ASGI app

```python
from personyze.contrib.asgi import PersonyzeASGI

app.add_middleware(PersonyzeASGI, api_key=os.environ["PERSONYZE_API_KEY"], inject=True)

@app.get("/checkout")
async def checkout(request: Request):
    decisions = await request.state.personyze.decide("urn:personyze:doc:checkout")
    ...
```

On an `AsyncClient`, so nothing blocks the event loop. `identify`, `document`
and `on_inject` are given the ASGI `scope`. Pass `client=AsyncClient(...)` for a
configured client; at shutdown, `await default_async_transport().aclose()` closes
its connections.

### Any WSGI app

```python
from personyze.contrib.wsgi import PersonyzeWSGI

app.wsgi_app = PersonyzeWSGI(app.wsgi_app, api_key=os.environ["PERSONYZE_API_KEY"], inject=True)
```

The visitor is `environ["personyze"]`; `identify`, `document` and `on_inject` are
given the `environ`; `session=` takes an object with `load(environ)` and
`save(environ, session_id)` to keep sessions somewhere you already have.

## Custom transport

The HTTP call is injectable — for tests, or to use a connection pool you already
have:

```python
def requests_transport(request):
    from personyze import HttpResponse
    response = SESSION.request(
        request.method, request.url, headers=dict(request.headers),
        data=request.body, timeout=request.timeout,
    )
    return HttpResponse(response.status_code, response.text)

client = Client(key, transport=requests_transport)
```

A transport returns an `HttpResponse` for **any** status (4xx and 5xx included),
raises `TransportError` only when there was no HTTP response at all, and must
answer within `request.timeout` — all of the call, not each read. An
`AsyncClient` transport is a coroutine; the client also holds every attempt to
the budget itself.

## Tests

No test leaves the machine: the transport tests talk to servers on 127.0.0.1,
everything else to fakes.

```bash
python3 -m unittest discover -s tests -t .     # or: pytest
```

The framework tests run where Django, Flask and Starlette are installed, and skip
elsewhere.

The live conformance suite from the shared SPEC — fresh session, session
persistence, `executed`, corrupt-session recovery, bad key, unreachable host,
session continuity, a visitor switch, a 64-bit visitor kept exactly, a new
32-bit guest upgraded and adopted, the tag's 64-bit visitor continued — runs
only with a real key (steps 9-11 on an account that mints 64-bit ids):

```bash
PERSONYZE_API_KEY=... python3 -m unittest tests.test_conformance_live -v
```

`for-developer/pythonsdk-test` in the repository has a test page for every
integration and a check of every feature against the live endpoint.

## See also

* [Server-side personalization and A/B testing](https://personyze.com/wiki/guide:server-side) — the protocol.
* [`ab_test`](https://personyze.com/wiki/rest:obj-ab_test) — the verdict endpoint.
* `../SPEC.md` — the contract every language port implements.
