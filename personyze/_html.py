"""HTML as a browser reads it, with every element's place in the source.

Content injection (:mod:`personyze.inject`) splices content into the page's own
text instead of re-serializing a parsed tree (SPEC section 10: a parse-and-print
round trip rewrites markup the customer never asked us to touch). So it needs
what a DOM does not keep: where each element starts, where its start tag ends,
where its end tag starts and where it ends.

Not :class:`html.parser.HTMLParser`, deliberately. It reports positions as line
and column, and what it reads as raw text, how it ends a comment and what it does
with a stray ``</`` all changed between Python 3.9 and 3.14 - 3.14 added
``xmp``/``iframe`` raw text and an RCDATA mode, and changed ``set_cdata_mode``'s
signature. A page must be read the same way on every Python this package
supports, so the tokenizer here is its own, about a hundred lines of the HTML
standard's tokenizer, and the tree builder follows the standard's rules where
they decide which element a placeholder selector finds:

* void elements; raw text (``script``, ``style``, ``noscript``, ``textarea``,
  ``title``, ``xmp``, ``iframe``, ``noembed``, ``noframes``) - the Node port's
  ``PARSE_OPTIONS``, plus the four raw-text elements browsers also have;
* implied end tags: ``p`` closed by a block, ``li``/``dt``/``dd``, ``option``/
  ``optgroup``, table rows, cells and sections, ``rp``/``rt``, headings;
* end tags matched within the standard's scopes, so a stray ``</div>`` inside a
  table cell does not close the cell's ancestors;
* ``svg`` and ``math``: self-closing tags, and the HTML tags that break out;
* ``template`` contents parsed, but never matched - a browser keeps them in a
  fragment that ``querySelector`` does not search.

The adoption agency algorithm (misnested ``<b><i></b></i>``) and implied
``html``/``head``/``body`` elements are not modelled: neither moves the
elements a placeholder points at in markup that renders as intended.

Plus a CSS selector engine for the subset placeholders use: type, ``*``, ``#id``,
``.class``, attribute selectors (every operator, the ``i``/``s`` flags), compounds,
the four combinators, selector lists (``querySelector``'s first match in document
order), the structural pseudo-classes (``:nth-*``, ``:first-*``, ``:last-*``,
``:only-*``, ``:root``, ``:empty``) and ``:not``/``:is``/``:where``. Anything else
raises :class:`SelectorError`. The Node port places with full CSS; this one does
not guess at what it does not read - the action is skipped and says why (SPEC
section 10: skip, never approximate).
"""

from __future__ import annotations

import functools
import html as _htmlmod
import re
from typing import Dict, List, Optional, Tuple, Union

__all__ = ["Document", "Element", "Text", "Comment", "SelectorError", "parse", "compile_selector"]

_WS = "\t\n\f\r "
_TAG_NAME = re.compile(r"[^\t\n\f\r />]+")
_ASCII_WS = re.compile(r"[ \t\n\r\f]+")

VOID = frozenset(
    "area base basefont bgsound br col embed frame hr img input keygen link meta param source track wbr".split()
)

#: Content is text up to the matching end tag. The Node port's PARSE_OPTIONS
#: (script, noscript, style, textarea, title), plus the four other raw-text
#: elements of the HTML standard.
RAW_TEXT = frozenset("script style noscript textarea title xmp iframe noembed noframes".split())

HEADINGS = frozenset("h1 h2 h3 h4 h5 h6".split())

#: A start tag of one of these closes an open ``p`` (in button scope).
_CLOSES_P = frozenset(
    (
        "address article aside blockquote center details dialog dir div dl fieldset figcaption figure footer "
        "form header hgroup hr main menu nav ol p pre search section summary table ul li dd dt plaintext "
        "listing xmp"
    ).split()
) | HEADINGS

#: The standard's "special" category: an ``li``/``dt``/``dd`` start tag looks
#: for an open one only as far as the first of these, and "any other end tag"
#: stops at one.
_SPECIAL = frozenset(
    (
        "address applet area article aside base basefont bgsound blockquote body br button caption center col "
        "colgroup dd details dir div dl dt embed fieldset figcaption figure footer form frame frameset head "
        "header hgroup hr html iframe img input keygen li link listing main marquee menu meta nav noembed "
        "noframes noscript object ol p param plaintext pre script search section select source style summary "
        "table tbody td template textarea tfoot th thead title tr track ul wbr xmp mi mo mn ms mtext "
        "annotation-xml foreignobject desc"
    ).split()
) | HEADINGS

_DEFAULT_SCOPE = frozenset(
    "applet caption html table td th marquee object template mi mo mn ms mtext annotation-xml foreignobject desc".split()
)
_BUTTON_SCOPE = _DEFAULT_SCOPE | {"button"}
_LIST_SCOPE = _DEFAULT_SCOPE | {"ol", "ul"}
_TABLE_SCOPE = frozenset({"html", "table", "template"})
_TABLE_TAGS = frozenset("table caption colgroup tbody thead tfoot tr td th".split())

#: What may stay in ``head``; any other start tag closes it, as a browser does.
_HEAD_CONTENT = frozenset("base basefont bgsound link meta noframes script style template title noscript head html".split())

#: Inside ``svg``/``math``, these start an HTML element again, ending the foreign content.
_BREAKOUT = frozenset(
    (
        "b big blockquote body br center code dd div dl dt em embed h1 h2 h3 h4 h5 h6 head hr i img li listing "
        "menu meta nobr ol p pre ruby s small span strong strike sub sup table tt u ul var"
    ).split()
)
#: Foreign elements whose content is HTML again.
_INTEGRATION_POINTS = frozenset("foreignobject desc title mi mo mn ms mtext annotation-xml".split())


class Text:
    """A run of text, raw - entities undecoded, as the source has it."""

    __slots__ = ("start", "end", "data")
    node_type = 3

    def __init__(self, start: int, end: int, data: str) -> None:
        self.start = start
        self.end = end
        self.data = data


class Comment:
    """A comment, or what the standard reads as one (``<!DOCTYPE>``, ``<?xml?>``)."""

    __slots__ = ("start", "end")
    node_type = 8

    def __init__(self, start: int, end: int) -> None:
        self.start = start
        self.end = end


Node = Union["Element", Text, Comment]


class Element:
    """One element and its place in the source.

    ``start`` is the ``<`` of its start tag and ``open_end`` just past that tag's
    ``>``. ``close_start`` is the ``<`` of its own end tag, or ``None`` when it has
    none - void, closed by another tag, or open at the end of the page. ``end`` is
    just past its end tag, or where it was implicitly closed.
    """

    __slots__ = (
        "tag",
        "attrs",
        "start",
        "open_end",
        "close_start",
        "end",
        "parent",
        "children",
        "in_template",
        "foreign",
        "siblings",
        "sibling_index",
    )
    node_type = 1

    def __init__(self, tag: str, attrs: Dict[str, str], start: int, open_end: int, parent: Optional["Element"], foreign: bool) -> None:
        self.tag = tag
        self.attrs = attrs
        self.start = start
        self.open_end = open_end
        self.close_start: Optional[int] = None
        self.end = open_end
        self.parent = parent
        self.children: List[Node] = []
        self.in_template = parent is not None and (parent.tag == "template" or parent.in_template)
        self.foreign = foreign
        self.siblings: List["Element"] = []
        self.sibling_index = 0

    @property
    def range(self) -> Tuple[int, int]:
        return (self.start, self.end)

    def __repr__(self) -> str:
        return "<Element {0} {1}-{2}>".format(self.tag, self.start, self.end)


class Document:
    """A parsed page: its top-level nodes, and every element in document order."""

    __slots__ = ("source", "children", "elements")

    def __init__(self, source: str) -> None:
        self.source = source
        self.children: List[Node] = []
        self.elements: List[Element] = []

    def query_selector(self, selector: str) -> Optional[Element]:
        """The first element in document order that ``selector`` matches, as
        ``document.querySelector`` finds it. Raises :class:`SelectorError` for a
        selector outside the subset this module reads.
        """
        compiled = compile_selector(selector)
        for element in self.elements:
            if not element.in_template and compiled.matches(element):
                return element
        return None

    def query_selector_all(self, selector: str) -> List[Element]:
        compiled = compile_selector(selector)
        return [e for e in self.elements if not e.in_template and compiled.matches(e)]


def parse(source: str) -> Document:
    """Read ``source`` as a browser would, keeping every element's offsets."""
    return _Builder(source).run()


class _Builder:
    def __init__(self, source: str) -> None:
        self.src = source
        self.n = len(source)
        self.doc = Document(source)
        self.stack: List[Element] = []

    # -- tokenizer ---------------------------------------------------------

    def run(self) -> Document:
        src, n = self.src, self.n
        pos = 0
        text_from = 0
        while pos < n:
            lt = src.find("<", pos)
            if lt < 0:
                break
            c = src[lt + 1] if lt + 1 < n else ""
            if c == "!" or c == "?":
                end = self._comment_end(lt) if src.startswith("<!--", lt) else self._bogus_end(lt + 2)
                self._text(text_from, lt)
                self._append(Comment(lt, end))
                pos = text_from = end
            elif c == "/":
                c2 = src[lt + 2] if lt + 2 < n else ""
                if _is_letter(c2):
                    tag = self._scan_tag(lt + 2)
                    self._text(text_from, lt)
                    if tag is None:
                        # End of file inside the tag: the standard drops the tag.
                        pos = text_from = n
                        break
                    self._end_tag(tag[0], lt, tag[2])
                    pos = text_from = tag[2]
                elif c2 == ">":
                    # `</>` is dropped altogether.
                    self._text(text_from, lt)
                    pos = text_from = lt + 3
                elif c2 == "":
                    pos = lt + 2
                else:
                    end = self._bogus_end(lt + 2)
                    self._text(text_from, lt)
                    self._append(Comment(lt, end))
                    pos = text_from = end
            elif _is_letter(c):
                tag = self._scan_tag(lt + 1)
                self._text(text_from, lt)
                if tag is None:
                    pos = text_from = n
                    break
                name, attrs, open_end, self_closing = tag
                element = self._start_tag(name, attrs, lt, open_end, self_closing)
                pos = text_from = open_end
                if element is not None and not element.foreign and self.stack and self.stack[-1] is element:
                    if name == "plaintext":
                        self._text(open_end, n)
                        pos = text_from = n
                    elif name in RAW_TEXT:
                        close = self._raw_text_end(name, open_end)
                        self._text(open_end, close)
                        pos = text_from = close
            else:
                pos = lt + 1
        self._text(text_from, n)
        while self.stack:
            self.stack.pop().end = n
        _index_siblings(self.doc.children)
        for element in self.doc.elements:
            _index_siblings(element.children)
        return self.doc

    def _scan_tag(self, name_at: int) -> Optional[Tuple[str, Dict[str, str], int, bool]]:
        """Name, attributes, the offset past the closing ``>``, and ``/>``. ``None``
        when the page ends inside the tag."""
        src, n = self.src, self.n
        m = _TAG_NAME.match(src, name_at)
        if m is None:
            return None
        name = m.group(0).lower()
        j = m.end()
        attrs: Dict[str, str] = {}
        while True:
            while j < n and src[j] in _WS:
                j += 1
            if j >= n:
                return None
            ch = src[j]
            if ch == ">":
                return name, attrs, j + 1, False
            if ch == "/":
                if src.startswith("/>", j):
                    return name, attrs, j + 2, True
                j += 1
                continue
            k = j + 1
            while k < n and src[k] not in "\t\n\f\r />=":
                k += 1
            attr = src[j:k].lower()
            j = k
            while j < n and src[j] in _WS:
                j += 1
            value = ""
            if j < n and src[j] == "=":
                j += 1
                while j < n and src[j] in _WS:
                    j += 1
                if j >= n:
                    return None
                quote = src[j]
                if quote == '"' or quote == "'":
                    close = src.find(quote, j + 1)
                    if close < 0:
                        return None
                    value = src[j + 1 : close]
                    j = close + 1
                elif quote != ">":
                    k = j
                    while k < n and src[k] not in "\t\n\f\r >":
                        k += 1
                    value = src[j:k]
                    j = k
            # The first of two same-named attributes is the one a browser keeps.
            if attr not in attrs:
                attrs[attr] = _htmlmod.unescape(value) if "&" in value else value

    def _comment_end(self, lt: int) -> int:
        src = self.src
        j = lt + 4
        if src.startswith(">", j):
            return j + 1
        if src.startswith("->", j):
            return j + 2
        while True:
            dash = src.find("--", j)
            if dash < 0:
                return self.n
            if src.startswith("-->", dash):
                return dash + 3
            if src.startswith("--!>", dash):
                return dash + 4
            j = dash + 1

    def _bogus_end(self, at: int) -> int:
        gt = self.src.find(">", at)
        return self.n if gt < 0 else gt + 1

    def _raw_text_end(self, name: str, at: int) -> int:
        """Where the raw text of ``name`` ends: its end tag, followed by what may
        follow a tag name. Without one, the rest of the page is its text."""
        pattern = _raw_end_pattern(name)
        m = pattern.search(self.src, at)
        return m.start() if m else self.n

    # -- tree --------------------------------------------------------------

    def _text(self, start: int, end: int) -> None:
        if end > start:
            self._append(Text(start, end, self.src[start:end]))

    def _append(self, node: Node) -> None:
        (self.stack[-1].children if self.stack else self.doc.children).append(node)

    def _in_foreign(self) -> bool:
        return bool(self.stack) and self.stack[-1].foreign and self.stack[-1].tag not in _INTEGRATION_POINTS

    def _start_tag(self, name: str, attrs: Dict[str, str], start: int, open_end: int, self_closing: bool) -> Optional[Element]:
        foreign = self._in_foreign()
        if foreign and (name in _BREAKOUT or (name == "font" and ({"color", "face", "size"} & set(attrs)))):
            while self._in_foreign():
                self._pop_implicit(start)
            foreign = False
        if not foreign:
            if name in ("html", "body", "head") and any(e.tag == name for e in self.stack):
                # A second <html> or <body> only adds attributes to the first.
                return None
            self._implied_ends(name, start)
        parent = self.stack[-1] if self.stack else None
        element = Element(name, attrs, start, open_end, parent, foreign or name in ("svg", "math"))
        self._append(element)
        self.doc.elements.append(element)
        if name in VOID and not foreign:
            return element
        if self_closing and element.foreign:
            return element
        self.stack.append(element)
        return element

    def _implied_ends(self, name: str, at: int) -> None:
        stack = self.stack
        if name not in _HEAD_CONTENT:
            for element in reversed(stack):
                if element.tag == "head":
                    self._close(element, at)
                    break
        if name == "li":
            self._close_list_item(("li",), at)
        elif name in ("dd", "dt"):
            self._close_list_item(("dd", "dt"), at)
        if name in _CLOSES_P:
            self._close_in_scope(("p",), _BUTTON_SCOPE, at)
        if name in HEADINGS and stack and stack[-1].tag in HEADINGS:
            self._pop_implicit(at)
        elif name == "option":
            if stack and stack[-1].tag == "option":
                self._pop_implicit(at)
        elif name == "optgroup":
            if stack and stack[-1].tag == "option":
                self._pop_implicit(at)
            if stack and stack[-1].tag == "optgroup":
                self._pop_implicit(at)
        elif name == "tr":
            self._close_before(("tr",), ("table", "tbody", "thead", "tfoot", "html", "template"), at)
        elif name in ("td", "th"):
            self._close_before(("td", "th"), ("tr", "table", "tbody", "thead", "tfoot", "html", "template"), at)
        elif name in ("thead", "tbody", "tfoot"):
            self._close_before(("thead", "tbody", "tfoot"), ("table", "html", "template"), at)
        elif name in ("rp", "rt"):
            if stack and stack[-1].tag in ("rp", "rt"):
                self._pop_implicit(at)
        elif name in ("button", "select"):
            self._close_in_scope((name,), _DEFAULT_SCOPE, at)

    def _close_list_item(self, names: Tuple[str, ...], at: int) -> None:
        for element in reversed(self.stack):
            if element.tag in names:
                self._close(element, at)
                return
            if element.tag in _SPECIAL and element.tag not in ("address", "div", "p"):
                return

    def _close_in_scope(self, names: Tuple[str, ...], scope: frozenset, at: int) -> None:
        for element in reversed(self.stack):
            if element.tag in names:
                self._close(element, at)
                return
            if element.tag in scope:
                return

    def _close_before(self, names: Tuple[str, ...], boundary: Tuple[str, ...], at: int) -> None:
        for element in reversed(self.stack):
            if element.tag in names:
                self._close(element, at)
                return
            if element.tag in boundary:
                return

    def _end_tag(self, name: str, at: int, end: int) -> None:
        if self._in_foreign():
            for element in reversed(self.stack):
                if element.tag == name:
                    self._close(element, at, end)
                    return
                if not element.foreign:
                    break
        if name in VOID:
            return
        if name in HEADINGS:
            targets: Tuple[str, ...] = tuple(HEADINGS)
            scope = _DEFAULT_SCOPE
        elif name == "li":
            targets, scope = ("li",), _LIST_SCOPE
        elif name == "p":
            targets, scope = ("p",), _BUTTON_SCOPE
        elif name in _TABLE_TAGS:
            targets, scope = (name,), _TABLE_SCOPE
        elif name in _SPECIAL:
            targets, scope = (name,), _DEFAULT_SCOPE
        else:
            # "Any other end tag": as far as the first special element.
            targets, scope = (name,), _SPECIAL
        for element in reversed(self.stack):
            if element.tag in targets:
                self._close(element, at, end)
                return
            if element.tag in scope:
                return

    def _close(self, element: Element, at: int, end: Optional[int] = None) -> None:
        """Pop up to and including ``element``. Everything above it ends where the
        closing token starts; ``element`` itself at its end tag when it has one."""
        while self.stack:
            top = self.stack.pop()
            if top is element:
                if end is None:
                    top.end = at
                else:
                    top.close_start = at
                    top.end = end
                return
            top.end = at

    def _pop_implicit(self, at: int) -> None:
        self.stack.pop().end = at


def _is_letter(c: str) -> bool:
    return len(c) == 1 and ("a" <= c <= "z" or "A" <= c <= "Z")


@functools.lru_cache(maxsize=32)
def _raw_end_pattern(name: str) -> "re.Pattern[str]":
    return re.compile(r"</" + re.escape(name) + r"(?=[\t\n\f\r />])", re.I)


def _index_siblings(nodes: List[Node]) -> None:
    elements = [node for node in nodes if isinstance(node, Element)]
    for index, element in enumerate(elements):
        element.siblings = elements
        element.sibling_index = index


# -- selectors ---------------------------------------------------------------


class SelectorError(ValueError):
    """A selector outside the subset this module reads, or not CSS at all."""


_IDENT = re.compile(r"(?:[A-Za-z0-9_\-]|[^\x00-\x7F]|\\(?:[0-9A-Fa-f]{1,6}[ \t\n\r\f]?|[^\n\r\f]))+")
_ESCAPE = re.compile(r"\\(?:([0-9A-Fa-f]{1,6})[ \t\n\r\f]?|(.))", re.S)
_NTH = re.compile(r"\s*(?:(odd|even)|([+-]?)(\d*)[nN]\s*(?:([+-])\s*(\d+))?|([+-]?\d+))\s*$", re.I)

_NTH_PSEUDOS = frozenset({"nth-child", "nth-last-child", "nth-of-type", "nth-last-of-type"})
_LIST_PSEUDOS = frozenset({"not", "is", "where"})
_SIMPLE_PSEUDOS = frozenset(
    {"first-child", "last-child", "only-child", "first-of-type", "last-of-type", "only-of-type", "root", "empty"}
)


def _unescape(text: str) -> str:
    def one(m: "re.Match[str]") -> str:
        if m.group(1):
            code = int(m.group(1), 16)
            return chr(code) if 0 < code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF else "�"
        return m.group(2)

    return _ESCAPE.sub(one, text) if "\\" in text else text


class _Compound:
    __slots__ = ("tag", "ids", "classes", "attrs", "pseudos")

    def __init__(self) -> None:
        self.tag: Optional[str] = None
        self.ids: List[str] = []
        self.classes: List[str] = []
        self.attrs: List[Tuple[str, Optional[str], str, bool]] = []
        self.pseudos: List[Tuple[str, object]] = []


class _Complex:
    """Compounds left to right, and the combinator before each but the first."""

    __slots__ = ("compounds", "combinators")

    def __init__(self, compounds: List[_Compound], combinators: List[str]) -> None:
        self.compounds = compounds
        self.combinators = combinators

    def matches(self, element: Element) -> bool:
        return _match_complex(element, self, len(self.compounds) - 1)


class Selector:
    """A compiled selector list."""

    __slots__ = ("text", "items")

    def __init__(self, text: str, items: List[_Complex]) -> None:
        self.text = text
        self.items = items

    def matches(self, element: Element) -> bool:
        return any(item.matches(element) for item in self.items)


@functools.lru_cache(maxsize=512)
def compile_selector(text: str) -> Selector:
    """Parse a selector list. Raises :class:`SelectorError` outside the subset."""
    return Selector(text, _SelectorParser(text).selector_list(nested=False))


class _SelectorParser:
    def __init__(self, text: str) -> None:
        self.s = text
        self.i = 0
        self.n = len(text)

    def fail(self, what: str) -> "SelectorError":
        return SelectorError("{0} at {1} in {2!r}".format(what, self.i, self.s))

    def peek(self) -> str:
        return self.s[self.i] if self.i < self.n else ""

    def ws(self) -> bool:
        start = self.i
        while self.i < self.n and self.s[self.i] in _WS:
            self.i += 1
        return self.i > start

    def ident(self) -> str:
        m = _IDENT.match(self.s, self.i)
        if m is None:
            raise self.fail("expected a name")
        self.i = m.end()
        return _unescape(m.group(0))

    def string(self) -> str:
        quote = self.s[self.i]
        j = self.i + 1
        out = []
        while j < self.n:
            c = self.s[j]
            if c == quote:
                self.i = j + 1
                return _unescape("".join(out))
            if c == "\\" and j + 1 < self.n:
                out.append(self.s[j : j + 2])
                j += 2
                continue
            out.append(c)
            j += 1
        raise self.fail("unterminated string")

    def selector_list(self, nested: bool) -> List[_Complex]:
        items = []
        while True:
            self.ws()
            items.append(self.complex())
            self.ws()
            c = self.peek()
            if c == ",":
                self.i += 1
                continue
            if (nested and c == ")") or (not nested and c == ""):
                return items
            raise self.fail("unexpected {0!r}".format(c))

    def complex(self) -> _Complex:
        compounds = [self.compound()]
        combinators: List[str] = []
        while True:
            spaced = self.ws()
            c = self.peek()
            if c in (">", "+", "~"):
                self.i += 1
                self.ws()
                combinators.append(c)
                compounds.append(self.compound())
            elif spaced and c not in (",", ")", ""):
                combinators.append(" ")
                compounds.append(self.compound())
            else:
                return _Complex(compounds, combinators)

    def compound(self) -> _Compound:
        compound = _Compound()
        start = self.i
        c = self.peek()
        if c == "*":
            self.i += 1
            compound.tag = "*"
        elif c and _IDENT.match(self.s, self.i):
            compound.tag = self.ident().lower()
        if self.peek() == "|":
            raise self.fail("namespaces are not supported")
        while True:
            c = self.peek()
            if c == "#":
                self.i += 1
                compound.ids.append(self.ident())
            elif c == ".":
                self.i += 1
                compound.classes.append(self.ident())
            elif c == "[":
                compound.attrs.append(self.attribute())
            elif c == ":":
                compound.pseudos.append(self.pseudo())
            else:
                break
        if self.i == start:
            raise self.fail("expected a selector")
        return compound

    def attribute(self) -> Tuple[str, Optional[str], str, bool]:
        self.i += 1
        self.ws()
        name = self.ident().lower()
        if self.peek() == "|" and self.s[self.i + 1 : self.i + 2] != "=":
            raise self.fail("namespaces are not supported")
        self.ws()
        c = self.peek()
        if c == "]":
            self.i += 1
            return (name, None, "", False)
        if c == "=":
            op = "="
            self.i += 1
        elif c in ("~", "|", "^", "$", "*") and self.s[self.i + 1 : self.i + 2] == "=":
            op = c + "="
            self.i += 2
        else:
            raise self.fail("expected an attribute operator")
        self.ws()
        value = self.string() if self.peek() in ('"', "'") else self.ident()
        self.ws()
        insensitive = False
        flag = self.peek()
        if flag in ("i", "I", "s", "S"):
            self.i += 1
            insensitive = flag in ("i", "I")
            self.ws()
        if self.peek() != "]":
            raise self.fail("expected ]")
        self.i += 1
        return (name, op, value, insensitive)

    def pseudo(self) -> Tuple[str, object]:
        self.i += 1
        if self.peek() == ":":
            raise self.fail("pseudo-elements are not supported")
        name = self.ident().lower()
        if self.peek() != "(":
            if name not in _SIMPLE_PSEUDOS:
                raise self.fail("unsupported :{0}".format(name))
            return (name, None)
        self.i += 1
        if name in _NTH_PSEUDOS:
            close = self.s.find(")", self.i)
            if close < 0:
                raise self.fail("unterminated :{0}(".format(name))
            m = _NTH.match(self.s[self.i : close])
            if m is None:
                raise self.fail("unsupported :{0}() argument".format(name))
            self.i = close + 1
            if m.group(1):
                ab = (2, 1) if m.group(1).lower() == "odd" else (2, 0)
            elif m.group(6) is not None:
                ab = (0, int(m.group(6)))
            else:
                a = int(m.group(2) + (m.group(3) or "1"))
                b = int(m.group(4) + m.group(5)) if m.group(4) else 0
                ab = (a, b)
            return (name, ab)
        if name in _LIST_PSEUDOS:
            items = self.selector_list(nested=True)
            self.i += 1
            return (name, items)
        raise self.fail("unsupported :{0}()".format(name))


def _match_complex(element: Element, cx: _Complex, k: int) -> bool:
    if not _match_compound(element, cx.compounds[k]):
        return False
    if k == 0:
        return True
    combinator = cx.combinators[k - 1]
    if combinator == ">":
        return element.parent is not None and _match_complex(element.parent, cx, k - 1)
    if combinator == " ":
        ancestor = element.parent
        while ancestor is not None:
            if _match_complex(ancestor, cx, k - 1):
                return True
            ancestor = ancestor.parent
        return False
    index = element.sibling_index - 1
    while index >= 0:
        if _match_complex(element.siblings[index], cx, k - 1):
            return True
        if combinator == "+":
            return False
        index -= 1
    return False


def _match_compound(element: Element, compound: _Compound) -> bool:
    if compound.tag is not None and compound.tag != "*" and element.tag != compound.tag:
        return False
    attrs = element.attrs
    for wanted in compound.ids:
        if attrs.get("id") != wanted:
            return False
    if compound.classes:
        classes = _ASCII_WS.split(attrs.get("class", "").strip(" \t\n\r\f"))
        for wanted in compound.classes:
            if wanted not in classes:
                return False
    for name, op, value, insensitive in compound.attrs:
        actual = attrs.get(name)
        if actual is None or (op is not None and not _match_attribute(actual, op, value, insensitive)):
            return False
    for name, argument in compound.pseudos:
        if not _match_pseudo(element, name, argument):
            return False
    return True


def _match_attribute(actual: str, op: str, value: str, insensitive: bool) -> bool:
    if insensitive:
        actual, value = actual.lower(), value.lower()
    if op == "=":
        return actual == value
    if op == "~=":
        return bool(value) and not _ASCII_WS.search(value) and value in _ASCII_WS.split(actual)
    if op == "|=":
        return actual == value or actual.startswith(value + "-")
    if not value:
        return False
    if op == "^=":
        return actual.startswith(value)
    if op == "$=":
        return actual.endswith(value)
    return value in actual


def _nth(ab: Tuple[int, int], position: int) -> bool:
    a, b = ab
    if a == 0:
        return position == b
    return (position - b) % a == 0 and (position - b) // a >= 0


def _match_pseudo(element: Element, name: str, argument: object) -> bool:
    siblings = element.siblings
    index = element.sibling_index
    if name == "first-child":
        return index == 0
    if name == "last-child":
        return index == len(siblings) - 1
    if name == "only-child":
        return len(siblings) == 1
    if name == "root":
        return element.parent is None and element.tag == "html"
    if name == "empty":
        return all(isinstance(child, Comment) for child in element.children)
    if name in _LIST_PSEUDOS:
        hit = any(item.matches(element) for item in argument)  # type: ignore[attr-defined]
        return not hit if name == "not" else hit
    same = [s for s in siblings if s.tag == element.tag]
    position = same.index(element)
    if name == "first-of-type":
        return position == 0
    if name == "last-of-type":
        return position == len(same) - 1
    if name == "only-of-type":
        return len(same) == 1
    ab = argument  # type: ignore[assignment]
    if name == "nth-child":
        return _nth(ab, index + 1)  # type: ignore[arg-type]
    if name == "nth-last-child":
        return _nth(ab, len(siblings) - index)  # type: ignore[arg-type]
    if name == "nth-of-type":
        return _nth(ab, position + 1)  # type: ignore[arg-type]
    return _nth(ab, len(same) - position)  # type: ignore[arg-type]
