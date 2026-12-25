"""Server-side content injection: each decided action's content in the page's
placeholders, where the browser tag would have put it.

The tag does this in the visitor's browser (``do_put_html`` in stat-track-lib).
Doing it on the server instead is the point of a server-side integration - the
page arrives already personalized, with no flash of default content and nothing
for an ad blocker to intercept - so the placement rules below are the tag's,
carried over one by one, as the Node port carries them (``inject.ts``; SPEC
section 10). Where a rule cannot be carried over, the action is SKIPPED and the
report says why, rather than placed somewhere approximate: an action that lands
in the wrong element is worse than one that does not land.

The page is never re-serialized. :mod:`personyze._html` finds the placeholder
elements and their source offsets, and the content is spliced into the original
string, so every byte the customer wrote outside a filled placeholder stays as
it was.

What the tag does that this cannot, and therefore skips:

* Templates. Content with ``class="$name"`` elements, ``ontplready`` handlers or
  client-side ``${...}`` substitution tokens is instantiated by the tag's
  template engine. Recommendation widgets are like this. With the tag on the
  page (``templates=True``) they go in as they are, and the tag instantiates them.
* Popups and overlays - actions with no placeholder.
* The tag's own selector extensions (``axis::tag``, ``:limit(n)``,
  ``:text_child_contains()``...) and visual-picker paths (a JSON array in
  ``html_id``) - and, unlike the Node port, CSS outside :mod:`personyze._html`'s
  subset (``:has()``, ``:checked``...): Node places those with a full CSS engine,
  this package reads what it can read exactly and skips the rest.
* Form fields and table rows as placeholders: the tag sets an input's value, or
  fills the first cell of a row.
"""

from __future__ import annotations

import json
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Generic, Iterable, List, Mapping, Optional, Sequence, Tuple, TypeVar, Union

from . import _html
from .errors import BadRequestError

__all__ = [
    "DEFAULT_ORDER",
    "ActionContent",
    "Placeholder",
    "Unit",
    "Filled",
    "ContentCatalog",
    "render_action",
    "allocate",
    "inject_units",
    "placement",
    "wrap",
    "open_tag_end",
    "with_style",
    "parse_html_change",
]

#: The tracker's default ``placeholder_order`` (``WConf::$default_placeholder_order``):
#: an action with no explicit order sorts after every ordered one.
DEFAULT_ORDER = 999

#: The tag's test for "a bare word, not CSS" (``RE_CSS_ID`` in stat-track-lib).
#: Such a word is matched as a tag name, an element id or a ``name`` attribute.
RE_CSS_ID = re.compile(r"""^[^.#*\[:>+~,'"]+$""")

_RE_START_TAG = re.compile(r"^<([A-Za-z][A-Za-z0-9_:-]*)")
_RE_END_TAG = re.compile(r"\s*/?>$")
_RE_STYLE = re.compile(r"""\sstyle\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.I)
_RE_TEMPLATE = re.compile(r"""\bontplready\b|\bclass\s*=\s*["']?[^"'>]*\$[A-Za-z_]""")
_RE_WHERE = re.compile(r"""ae_where["']?\s*:\s*["']?([a-z]+)""", re.I)
_RE_ADD_ELEM = re.compile(r"""add_elem["']?\s*:\s*["']?([a-z][a-z0-9-]*)""", re.I)

#: Elements the tag never fills from inside: content replaces them, unless the
#: placeholder says before or after (``do_put_html``).
FORCE_REPLACE = frozenset(
    {"table", "img", "hr", "meter", "progress", "iframe", "embed", "video", "object", "canvas", "svg", "ul", "ol", "menu"}
)

#: Elements the tag treats specially in ways a string splice cannot follow.
UNSUPPORTED_TARGETS = frozenset({"input", "textarea", "select", "tbody", "tr"})

PLACEHOLDER_BASIC_COLUMNS = ("id", "name", "html_id", "units_count_max")
# Not `match_many`: with it the tag still attaches each action to one element, the first.
PLACEHOLDER_PLACEMENT_COLUMNS = ("html_change", "style_override_empty", "style_override_occupied")
MAX_CACHED = 2000

WHERES = ("inside", "before", "after", "replace")

Report = Dict[str, List[Dict[str, Any]]]
T = TypeVar("T")


@dataclass(frozen=True)
class ActionContent:
    """One action's content, as ``GET /rest/actions`` describes it."""

    id: int
    content_type: str
    #: The name of the param that holds the HTML, and the key of the visitor's ``data``.
    param: str
    #: With server-side substitution: the static text before the visitor's span.
    #: Without it: the whole content.
    begin: str
    end: str
    placeholders: Tuple[int, ...] = ()
    order: int = DEFAULT_ORDER


@dataclass(frozen=True)
class Placeholder:
    id: int
    name: str = ""
    html_id: str = ""
    units_count_max: int = 1
    where: str = "inside"
    #: The wrapper for multi-node content. The tag's own default is ``font``.
    add_elem: str = "font"
    style_empty: str = ""
    style_occupied: str = ""
    #: It shows on some pages only, or at a different element on different pages.
    #: Which of them is this page's, only the browser tag decides - see :func:`allocate`.
    has_spots: bool = False


@dataclass(frozen=True)
class Unit:
    """What the page should hold for one decided action: its rendered HTML and
    the placeholders it may go into, in the order the tag would try them."""

    action_id: int
    html: str
    placeholders: Tuple[Placeholder, ...]
    order: int = DEFAULT_ORDER


@dataclass
class Filled(Generic[T]):
    """A placeholder as one page has it - an element here - and its units, in order."""

    placeholder: Placeholder
    target: T
    units: List[Unit] = field(default_factory=list)


def render_action(content: ActionContent, data: Optional[Mapping[str, Any]], templates: bool = False) -> Tuple[Optional[str], Optional[str]]:
    """The action's HTML for this visitor, or why it cannot be rendered on a server.

    Returns ``(html, None)`` or ``(None, reason)``. ``begin + data[param] + end``
    is the formula the Android SDK and the tag both use. ``${action_id}`` is the
    one client-side token that needs nothing but the id; any other ``${...}`` left
    over needs the tag's substitution engine.
    """
    if content.content_type != "text/html":
        return None, "content type {0} is not HTML".format(content.content_type or "none")
    if not content.param:
        return None, "the action has no content"
    value = (data or {}).get(content.param)
    html = (content.begin + ("" if value is None else str(value)) + content.end).replace("${action_id}", str(content.id))
    if not html.strip():
        return None, "the content is empty"
    if "${" in html:
        return None, "the content uses client-side substitution (${...}), which needs the browser tag"
    # With the tag on the page (`templates`), a template goes in as it is: the tag adopts the node
    # and instantiates it where it stands (stat-track-lib ssr_take_placed / do_put_html).
    if not templates and _RE_TEMPLATE.search(html):
        return None, "the content is a Personyze template ($class / ontplready), which needs the browser tag"
    return html, None


def allocate(units: Iterable[Unit], resolve: Callable[[Placeholder], Union[T, str]]) -> Tuple[List["Filled[T]"], List[Dict[str, Any]]]:
    """Which placeholder each unit goes into, by the tag's rules (``init_container`` / ``put_html``):

    * actions in ``placeholder_order``, then id;
    * each into the FIRST of its placeholders that resolves and still has room
      (``units_count_max``), and only that one.

    ``resolve`` says what a placeholder is on this page, or - as a string - why it
    is nothing here. Asked once per placeholder. The result is in fill order: the
    placeholder its first unit went into first.

    A placeholder with spots (``has_spots``) ends the search: the unit is left to
    the tag. ``html_id`` is then only one of its places, and maybe not one of this
    page's. Nor may the unit go on to its next placeholder: the tag, which knows the
    page, may well show it in this one.
    """
    resolved: Dict[int, Union[T, str]] = {}
    filled: "OrderedDict[int, Filled[T]]" = OrderedDict()
    skipped: List[Dict[str, Any]] = []
    for unit in sorted(units, key=lambda u: (u.order, u.action_id)):
        reason = "" if unit.placeholders else "no placeholder: a popup or overlay, which needs the browser tag"
        into: Optional[Filled[T]] = None
        for placeholder in unit.placeholders:
            if placeholder.has_spots:
                reason = "placeholder {0} shows in different places on different pages, which needs the browser tag".format(placeholder.id)
                break
            if placeholder.id not in resolved:
                resolved[placeholder.id] = resolve(placeholder)
            target = resolved[placeholder.id]
            if isinstance(target, str):
                reason = reason or target
                continue
            slot = filled.get(placeholder.id) or Filled(placeholder, target)
            if len(slot.units) >= placeholder.units_count_max:
                reason = reason or "placeholder {0} is full ({1})".format(placeholder.id, placeholder.units_count_max)
                continue
            into = slot
            break
        if into is None:
            skipped.append({"action_id": unit.action_id, "reason": reason})
            continue
        into.units.append(unit)
        filled.setdefault(into.placeholder.id, into)
    return list(filled.values()), skipped


def inject_units(page: str, units: Sequence[Unit], *, mark: bool = False) -> Tuple[str, Report]:
    """Splice the units into the page. Pure: no network.

    Follows the tag's placement (``init_container`` / ``put_html`` / ``do_put_html``):

    * which units go where: see :func:`allocate`;
    * the first element the selector matches - with ``match_many`` the tag still
      attaches each action to a single element;
    * inside (the default: the element's own children are replaced), before,
      after or replace, as ``html_change`` says; tables, images, lists and other
      elements without meaningful children are always replaced;
    * content of more than one top-level node wrapped in ``add_elem``, or
      ``<font>`` when the placeholder has no ``html_change`` - the tag's own default;
    * the placeholder element gets ``style_override_empty`` and then
      ``style_override_occupied`` added to its inline style.

    ``mark``: the Personyze tag will be on the page and take the visit over (SPEC
    10.1). Each unit then goes in as ONE element carrying ``data-pz-action`` and
    ``data-pz-order``, which the tag adopts instead of building the action again;
    and a "replace" placeholder is hidden rather than removed, because the tag
    finds the action's place through that element and does the replacing itself.

    Returns the page and the report: ``{"injected": [{"action_id",
    "placeholder_id"}], "skipped": [{"action_id", "reason"}]}``.
    """
    report: Report = {"injected": [], "skipped": []}
    if not units:
        return page, report
    document = _html.parse(page)
    filled, skipped = allocate(units, lambda placeholder: _resolve(document, placeholder))
    report["skipped"].extend(skipped)

    # Two placeholders whose ranges overlap - one inside the other - cannot both be
    # spliced. The one filled first wins, as in the tag: filling an element removes
    # its children, so a placeholder among them is gone when its turn comes. Slots
    # are in fill order already.
    accepted: List[Tuple[Filled[_html.Element], int, int, str]] = []
    for slot in filled:
        start, end = slot.target.start, slot.target.end
        if any(start < other.target.end and other.target.start < end for other, _, _, _ in accepted):
            for unit in slot.units:
                report["skipped"].append(
                    {
                        "action_id": unit.action_id,
                        "reason": "placeholder {0} is inside or around another placeholder filled first".format(slot.placeholder.id),
                    }
                )
            continue
        content = "".join(wrap(unit.html, slot.placeholder, unit if mark else None) for unit in slot.units)
        accepted.append((slot, *_splice(page, slot.target, slot.placeholder, content, mark)))
    # Applied from the end of the page backwards, so earlier offsets stay valid.
    html = page
    for slot, start, end, text in sorted(accepted, key=lambda a: a[1], reverse=True):
        html = html[:start] + text + html[end:]
        for unit in slot.units:
            report["injected"].append({"action_id": unit.action_id, "placeholder_id": slot.placeholder.id})
    report["injected"].sort(key=lambda i: i["action_id"])
    return html, report


def _resolve(document: _html.Document, placeholder: Placeholder) -> Union[_html.Element, str]:
    """The element a placeholder points at, or why there is none."""
    selector = placeholder.html_id.strip()
    if not selector:
        return "placeholder {0} has no selector".format(placeholder.id)
    if selector.startswith("["):
        try:
            if isinstance(json.loads(selector), list):
                return "placeholder {0} is a visual-picker path, which only the browser tag resolves".format(placeholder.id)
        except ValueError:
            # Not JSON: a CSS attribute selector, as the tag reads it too.
            pass
    query = '{0},#{0},*[name="{0}"]'.format(selector) if RE_CSS_ID.match(selector) else selector
    try:
        element = document.query_selector(query)
    except _html.SelectorError:
        return "placeholder {0}: selector {1} uses syntax only the browser tag supports".format(placeholder.id, _js_string(selector))
    if element is None:
        return "placeholder {0}: nothing on the page matches {1}".format(placeholder.id, _js_string(selector))
    if element.tag in UNSUPPORTED_TARGETS:
        return "placeholder {0} is a <{1}>, which only the browser tag fills".format(placeholder.id, element.tag)
    return element


def placement(tag_name: str, where: str) -> Tuple[Optional[str], Optional[str]]:
    """Where content goes for a placeholder element of this tag name, or why it
    cannot go there: ``(where, None)`` or ``(None, reason)``.

    The tag fills a table, an image, a list and the rest of ``FORCE_REPLACE`` by
    replacing it, unless the placeholder says before or after, and fills form
    fields and table rows in ways a page that is not live in a browser cannot
    follow.
    """
    tag = tag_name.lower()
    if tag in UNSUPPORTED_TARGETS:
        return None, "<{0}>, which only the browser tag fills".format(tag)
    if tag in FORCE_REPLACE and where not in ("before", "after"):
        return "replace", None
    return where, None


def wrap(html: str, placeholder: Placeholder, unit: Optional[Unit] = None) -> str:
    """The tag inserts a lone top-level node as it is, and wraps anything else in
    ``add_elem``. Marked for the tag (``unit``), the root must be an element that
    carries the marks, so a lone text node is wrapped too.
    """
    trimmed = html.strip()
    nodes = [n for n in _html.parse(trimmed).children if not isinstance(n, _html.Text) or n.data.strip()]
    lone = len(nodes) == 1 and (unit is None or isinstance(nodes[0], _html.Element))
    out = trimmed if lone else "<{0}>{1}</{0}>".format(placeholder.add_elem, trimmed)
    if unit is None:
        return out
    return _RE_START_TAG.sub(
        lambda m: '<{0} data-pz-action="{1}" data-pz-order="{2}"'.format(m.group(1), unit.action_id, unit.order), out, count=1
    )


def _splice(page: str, element: _html.Element, placeholder: Placeholder, content: str, mark: bool) -> Tuple[int, int, str]:
    start, end = element.start, element.end
    where, _ = placement(element.tag, placeholder.where)
    open_end = element.open_end
    if where == "replace":
        if mark:
            return start, open_end, content + with_style(page[start:open_end], "display:none")
        return start, end, content
    open_tag = with_style(page[start:open_end], "; ".join(s for s in (placeholder.style_empty, placeholder.style_occupied) if s))
    if where == "before":
        return start, open_end, content + open_tag
    if where == "after":
        return start, end, open_tag + page[open_end:end] + content
    # Inside: the element's own children go, as the tag removes them. Up to its
    # own end tag - the parser knows where that is, so no searching backwards for
    # the last "</tag" in its range as the Node port does.
    inner_end = element.close_start if element.close_start is not None else end
    return start, inner_end, open_tag + content


def open_tag_end(page: str, start: int, end: int) -> int:
    """Offset just past the ``>`` of the start tag at ``start``, quotes respected.

    Kept for parity with the Node port; :func:`inject_units` takes the offset
    from the parser, which reads unquoted attribute values as a browser does.
    """
    quote = ""
    for i in range(start + 1, end):
        c = page[i]
        if quote:
            if c == quote:
                quote = ""
        elif c == '"' or c == "'":
            quote = c
        elif c == ">":
            return i + 1
    return end


def with_style(open_tag: str, css: str) -> str:
    """The start tag with ``css`` appended to its inline style."""
    if not css:
        return open_tag
    escaped = css.replace("&", "&amp;").replace('"', "&quot;")
    m = _RE_STYLE.search(open_tag)
    if m is None:
        return _RE_END_TAG.sub(lambda s: ' style="{0}"{1}'.format(escaped, s.group(0).strip()), open_tag, count=1)
    current = next(g for g in (m.group(1), m.group(2), m.group(3), "") if g is not None).strip()
    if current.endswith(";"):
        current = current[:-1]
    merged = "{0}; {1}".format(current.replace('"', "&quot;"), escaped) if current else escaped
    return open_tag[: m.start()] + ' style="{0}"'.format(merged) + open_tag[m.end() :]


def parse_html_change(text: str) -> Tuple[str, str]:
    """``(where, add_elem)`` out of a placeholder's ``html_change``.

    It is a JS object literal the tag ``eval``s - ``{ae_where:'after', add_elem:'div'}``
    - and the panel saves it as JSON, ``{"ae_where":"after","add_elem":"div"}``.
    Read for its two keys in either form rather than evaluated: nothing from the
    server is run as code here.
    """
    where_match = _RE_WHERE.search(text or "")
    add_match = _RE_ADD_ELEM.search(text or "")
    where = where_match.group(1).lower() if where_match else ""
    # The tag's own fallback when html_change is empty; the panel always saves 'div'.
    return (where if where in ("before", "after", "replace") else "inside", add_match.group(1).lower() if add_match else "font")


def html_change_has_spots(text: str) -> bool:
    """Does ``html_change`` limit the placeholder to some pages (``pages``), or give
    it other elements on other pages (``spots``)? Only the panel's JSON form can: a
    JS literal is older than both."""
    try:
        change = json.loads(text or "")
    except (ValueError, RecursionError):
        return False
    return isinstance(change, dict) and any(isinstance(change.get(key), list) and len(change[key]) > 0 for key in ("pages", "spots"))


def _js_string(text: str) -> str:
    """``JSON.stringify(text)``, so the reasons read as the Node port's do."""
    return json.dumps(text, ensure_ascii=False)


# -- content catalog -----------------------------------------------------------


class ContentCatalog:
    """Action content and placeholder definitions, fetched once per configuration.

    Neither depends on the visitor, so both are cached across requests and users;
    only the decision (SPEC section 8) must never be. ``cache_version`` changes
    whenever the account's configuration does, so an entry fetched under another
    version is fetched again. Bounded: the oldest entries go past ``max_cached``.

    One instance per process, shared by every request: the sync path is
    thread-safe, and the async path never awaits while holding the lock.
    """

    def __init__(self, max_cached: int = MAX_CACHED) -> None:
        self._max = max_cached
        self._lock = threading.Lock()
        self._actions: "OrderedDict[int, Tuple[int, ActionContent]]" = OrderedDict()
        self._placeholders: "OrderedDict[int, Tuple[int, Placeholder]]" = OrderedDict()
        self._placement_columns = True

    def units(self, client: Any, decisions: Any, *, templates: bool = False) -> Tuple[List[Unit], List[Dict[str, Any]]]:
        """The units for these decisions, and the actions that cannot become one.
        Raises what ``client.actions()`` / ``client.placeholders()`` raise."""
        version, ids = _decided(decisions)
        missing = self._missing(self._actions, ids, version)
        if missing:
            self._store_actions(client.actions(missing), version)
        contents = self._hits(self._actions, ids)
        placeholder_ids = _placeholder_ids(contents)
        missing = self._missing(self._placeholders, placeholder_ids, version)
        if missing:
            columns = self._columns()
            try:
                rows = client.placeholders(missing, columns)
            except BadRequestError as exc:
                if not self._fall_back(columns, exc):
                    raise
                rows = client.placeholders(missing, list(PLACEHOLDER_BASIC_COLUMNS))
            self._store_placeholders(rows, version)
        return self._build(decisions, contents, self._hits(self._placeholders, placeholder_ids), templates)

    async def aunits(self, client: Any, decisions: Any, *, templates: bool = False) -> Tuple[List[Unit], List[Dict[str, Any]]]:
        """:meth:`units` for an ``AsyncClient``."""
        version, ids = _decided(decisions)
        missing = self._missing(self._actions, ids, version)
        if missing:
            self._store_actions(await client.actions(missing), version)
        contents = self._hits(self._actions, ids)
        placeholder_ids = _placeholder_ids(contents)
        missing = self._missing(self._placeholders, placeholder_ids, version)
        if missing:
            columns = self._columns()
            try:
                rows = await client.placeholders(missing, columns)
            except BadRequestError as exc:
                if not self._fall_back(columns, exc):
                    raise
                rows = await client.placeholders(missing, list(PLACEHOLDER_BASIC_COLUMNS))
            self._store_placeholders(rows, version)
        return self._build(decisions, contents, self._hits(self._placeholders, placeholder_ids), templates)

    def clear(self) -> None:
        with self._lock:
            self._actions.clear()
            self._placeholders.clear()

    def _columns(self) -> List[str]:
        with self._lock:
            placement_columns = self._placement_columns
        return list(PLACEHOLDER_BASIC_COLUMNS + (PLACEHOLDER_PLACEMENT_COLUMNS if placement_columns else ()))

    def _fall_back(self, columns: List[str], exc: BadRequestError) -> bool:
        """A server older than the placement columns answers 400 for them. Fall back
        to what it has - every placeholder then fills from inside, the tag's
        default - and stop asking for the rest of the process's life."""
        if len(columns) == len(PLACEHOLDER_BASIC_COLUMNS) or "doesn't exist" not in str(exc).lower():
            return False
        with self._lock:
            self._placement_columns = False
        return True

    def _missing(self, cache: "OrderedDict[int, Tuple[int, Any]]", ids: List[int], version: int) -> List[int]:
        with self._lock:
            return [i for i in ids if cache.get(i, (None,))[0] != version]

    def _hits(self, cache: "OrderedDict[int, Tuple[int, T]]", ids: List[int]) -> Dict[int, T]:
        with self._lock:
            return {i: cache[i][1] for i in ids if i in cache}

    def _remember(self, cache: "OrderedDict[int, Tuple[int, Any]]", key: int, value: Tuple[int, Any]) -> None:
        cache.pop(key, None)
        cache[key] = value
        while len(cache) > self._max:
            cache.popitem(last=False)

    def _store_actions(self, rows: Iterable[Mapping[str, Any]], version: int) -> None:
        contents = [_to_action_content(row) for row in rows if isinstance(row, Mapping)]
        with self._lock:
            for content in contents:
                self._remember(self._actions, content.id, (version, content))

    def _store_placeholders(self, rows: Iterable[Mapping[str, Any]], version: int) -> None:
        placeholders = [_to_placeholder(row) for row in rows if isinstance(row, Mapping)]
        with self._lock:
            for placeholder in placeholders:
                self._remember(self._placeholders, placeholder.id, (version, placeholder))

    @staticmethod
    def _build(
        decisions: Any,
        contents: Dict[int, ActionContent],
        placeholders: Dict[int, Placeholder],
        templates: bool,
    ) -> Tuple[List[Unit], List[Dict[str, Any]]]:
        units: List[Unit] = []
        skipped: List[Dict[str, Any]] = []
        for action in decisions.actions:
            action_id = _int(action.get("id")) if isinstance(action, Mapping) else None
            if action_id is None:
                continue
            content = contents.get(action_id)
            if content is None:
                skipped.append({"action_id": action_id, "reason": "the actions endpoint did not return this action"})
                continue
            data = action.get("data")
            html, reason = render_action(content, data if isinstance(data, Mapping) else None, templates)
            if html is None:
                skipped.append({"action_id": action_id, "reason": reason})
                continue
            units.append(
                Unit(
                    action_id=action_id,
                    html=html,
                    placeholders=tuple(placeholders[p] for p in content.placeholders if p in placeholders),
                    order=content.order,
                )
            )
        return units, skipped


def _decided(decisions: Any) -> Tuple[int, List[int]]:
    version = decisions.cache_version or 0
    ids: List[int] = []
    for action in decisions.actions:
        action_id = _int(action.get("id")) if isinstance(action, Mapping) else None
        if action_id is not None and action_id not in ids:
            ids.append(action_id)
    return version, ids


def _placeholder_ids(contents: Dict[int, ActionContent]) -> List[int]:
    out: List[int] = []
    for content in contents.values():
        for placeholder_id in content.placeholders:
            if placeholder_id not in out:
                out.append(placeholder_id)
    return out


def _int(value: Any, default: Optional[int] = None) -> Optional[int]:
    if value is None or value == "" or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        return int(number) if number == number and number not in (float("inf"), float("-inf")) else default


def _to_action_content(row: Mapping[str, Any]) -> ActionContent:
    placeholders = row.get("placeholders")
    order = row.get("placeholder_order")
    return ActionContent(
        id=_int(row.get("id"), 0) or 0,
        content_type=str(row.get("content_type") or ""),
        param=str(row.get("content_param") or ""),
        begin=str(row.get("content_begin") or ""),
        end=str(row.get("content_end") or ""),
        placeholders=tuple(p for p in (_int(v) for v in placeholders) if p is not None) if isinstance(placeholders, list) else (),
        order=DEFAULT_ORDER if order is None or order == "" else _int(order, DEFAULT_ORDER),  # type: ignore[arg-type]
    )


def _to_placeholder(row: Mapping[str, Any]) -> Placeholder:
    html_change = str(row.get("html_change") or "")
    where, add_elem = parse_html_change(html_change)
    max_units = row.get("units_count_max")
    return Placeholder(
        id=_int(row.get("id"), 0) or 0,
        name=str(row.get("name") or ""),
        html_id=str(row.get("html_id") or ""),
        units_count_max=_int(max_units, 1) if max_units is not None else 1,  # type: ignore[arg-type]
        where=where,
        add_elem=add_elem,
        style_empty=str(row.get("style_override_empty") or "").strip(),
        style_occupied=str(row.get("style_override_occupied") or "").strip(),
        has_spots=html_change_has_spots(html_change),
    )
