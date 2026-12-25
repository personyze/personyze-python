"""Content injection - no network. The placement rules are the browser tag's
(``do_put_html`` in stat-track-lib), so each test names the rule it holds. Ported
from the Node SDK's test/inject.test.js and the placement half of tracker.test.js.
"""

from __future__ import annotations

import asyncio
import threading
import unittest
from types import SimpleNamespace

from personyze.errors import BadRequestError, TransportError
from personyze.inject import (
    ActionContent,
    ContentCatalog,
    Placeholder,
    Unit,
    allocate,
    html_change_has_spots,
    inject_units,
    open_tag_end,
    parse_html_change,
    placement,
    render_action,
    with_style,
    wrap,
)


def placeholder(id, html_id, **extra):
    return Placeholder(id=id, name="p{0}".format(id), html_id=html_id, **extra)


def unit(action_id, html, placeholders, order=999):
    return Unit(action_id=action_id, html=html, placeholders=tuple(placeholders), order=order)


PAGE = (
    '<!doctype html><html><head><title>T</title></head><body>\n<header><nav class=main>Default <b>nav</b></nav></header>\n'
    '<div id="hero">Default hero</div>\n<p name="slot">x</p>\n<img src="banner.png" alt="">\n</body></html>'
)


class TestPlacement(unittest.TestCase):
    def test_inside_is_the_default_and_everything_else_stays_byte_for_byte(self):
        html, report = inject_units(PAGE, [unit(1, "<b>Hi</b>", [placeholder(10, "#hero")])])
        self.assertEqual(html, PAGE.replace('<div id="hero">Default hero</div>', '<div id="hero"><b>Hi</b></div>'))
        self.assertEqual(report, {"injected": [{"action_id": 1, "placeholder_id": 10}], "skipped": []})

    def test_a_bare_word_is_a_tag_name_an_id_or_a_name_attribute(self):
        def fill(html_id):
            return inject_units(PAGE, [unit(1, "<i>A</i>", [placeholder(10, html_id)])])[0]

        self.assertRegex(fill("hero"), r'<div id="hero"><i>A</i></div>')
        self.assertRegex(fill("slot"), r'<p name="slot"><i>A</i></p>')
        # "header nav" has no CSS punctuation, so it becomes `header nav,#header nav,*[name="header nav"]` -
        # and the first is a descendant selector.
        self.assertRegex(fill("header nav"), r"<nav class=main><i>A</i></nav>")

    def test_before_after_and_replace_come_from_html_change(self):
        def at(where):
            return inject_units(PAGE, [unit(1, "<i>A</i>", [placeholder(10, "#hero", where=where)])])[0]

        self.assertRegex(at("before"), r'<i>A</i><div id="hero">Default hero</div>')
        self.assertRegex(at("after"), r'<div id="hero">Default hero</div><i>A</i>')
        self.assertRegex(at("replace"), r"\n<i>A</i>\n<p name")

    def test_parse_html_change_reads_both_forms(self):
        self.assertEqual(parse_html_change("{ae_where:'after', add_elem:'div'}"), ("after", "div"))
        self.assertEqual(parse_html_change(""), ("inside", "font"))
        # As the panel saves it.
        self.assertEqual(parse_html_change('{"ae_where":"after","add_elem":"div"}'), ("after", "div"))
        self.assertEqual(parse_html_change('{"ae_where": "replace"}'), ("replace", "font"))
        self.assertEqual(parse_html_change("{ae_where:'sideways'}"), ("inside", "font"))

    def test_a_placeholder_with_pages_or_spots_is_left_to_the_tag(self):
        spots = placeholder(10, "#hero", has_spots=True)
        reason = "placeholder 10 shows in different places on different pages, which needs the browser tag"
        page, report = inject_units(PAGE, [unit(1, "<i>A</i>", [spots, placeholder(11, "slot")])])
        self.assertEqual(page, PAGE)
        self.assertEqual(report["injected"], [])
        self.assertEqual(report["skipped"], [{"action_id": 1, "reason": reason}])
        # A plain one before it is still filled: the tag tries it first too.
        report = inject_units(PAGE, [unit(1, "<i>A</i>", [placeholder(11, "slot"), spots])])[1]
        self.assertEqual(report["skipped"], [])
        self.assertEqual(len(report["injected"]), 1)

    def test_html_change_has_spots(self):
        self.assertIs(html_change_has_spots('{"ae_where":"after","add_elem":"div","pages":["*/product/*"]}'), True)
        self.assertIs(
            html_change_has_spots('{"ae_where":"after","spots":[{"pages":["group:7"],"html_id":"#b","ae_where":"after"}]}'), True
        )
        for plain in ("", "{ae_where:'after', add_elem:'div'}", '{"ae_where":"after"}', '{"pages":[],"spots":[]}', '{"spots":"x"}', "null", "[1]"):
            self.assertIs(html_change_has_spots(plain), False, plain)

    def test_an_image_is_always_replaced_unless_before_or_after(self):
        self.assertRegex(inject_units(PAGE, [unit(1, "<i>A</i>", [placeholder(10, "img")])])[0], r"\n<i>A</i>\n</body>")
        self.assertRegex(
            inject_units(PAGE, [unit(1, "<i>A</i>", [placeholder(10, "img", where="after")])])[0],
            r'<img src="banner.png" alt=""><i>A</i>',
        )
        self.assertEqual(placement("UL", "inside"), ("replace", None))
        self.assertEqual(placement("ul", "before"), ("before", None))
        self.assertEqual(placement("tr", "inside")[0], None)

    def test_one_top_level_node_as_it_is_more_wrapped_in_add_elem_or_font(self):
        self.assertRegex(
            inject_units(PAGE, [unit(1, "text <b>and</b> more", [placeholder(10, "#hero")])])[0],
            r'<div id="hero"><font>text <b>and</b> more</font></div>',
        )
        self.assertRegex(
            inject_units(PAGE, [unit(1, "<b>1</b><b>2</b>", [placeholder(10, "#hero", add_elem="div", where="after")])])[0],
            r"</div><div><b>1</b><b>2</b></div>",
        )
        self.assertEqual(wrap("  <b>x</b>  ", placeholder(1, "#a")), "<b>x</b>")
        self.assertEqual(wrap("<!--c--><b>x</b>", placeholder(1, "#a")), "<font><!--c--><b>x</b></font>")

    def test_units_count_max_first_in_order_fill_it_the_rest_are_skipped(self):
        p = placeholder(10, "#hero", units_count_max=2)
        html, report = inject_units(PAGE, [unit(3, "<i>3</i>", [p]), unit(1, "<i>1</i>", [p], 5), unit(2, "<i>2</i>", [p], 1)])
        self.assertRegex(html, r'<div id="hero"><i>2</i><i>1</i></div>')
        self.assertEqual([i["action_id"] for i in report["injected"]], [1, 2])
        self.assertEqual(report["skipped"], [{"action_id": 3, "reason": "placeholder 10 is full (2)"}])

    def test_an_action_goes_into_the_first_placeholder_that_resolves_and_only_that(self):
        html, report = inject_units(
            PAGE, [unit(1, "<i>A</i>", [placeholder(10, "#absent"), placeholder(11, "#hero"), placeholder(12, "slot")])]
        )
        self.assertRegex(html, r'<div id="hero"><i>A</i></div>')
        self.assertRegex(html, r'<p name="slot">x</p>')
        self.assertEqual(report["injected"], [{"action_id": 1, "placeholder_id": 11}])

    def test_style_overrides_merge_with_the_elements_own_style(self):
        page = '<div id="hero" style="color:red">x</div><div id="b">y</div>'
        html, _ = inject_units(
            page,
            [
                unit(1, "<i>A</i>", [placeholder(10, "#hero", style_empty="min-height:2em", style_occupied='border:1px solid "x"')]),
                unit(2, "<i>B</i>", [placeholder(11, "#b", style_occupied="padding:1em")]),
            ],
        )
        self.assertEqual(
            html,
            '<div id="hero" style="color:red; min-height:2em; border:1px solid &quot;x&quot;"><i>A</i></div>'
            '<div id="b" style="padding:1em"><i>B</i></div>',
        )
        self.assertEqual(with_style("<br/>", "a:b"), '<br style="a:b"/>')
        self.assertEqual(with_style("<p style='x:y;'>", "a:b"), '<p style="x:y; a:b">')

    def test_skipped_with_the_reason(self):
        page = PAGE + "<input name=q>"
        html, report = inject_units(
            page,
            [
                unit(1, "<i>A</i>", []),
                unit(2, "<i>A</i>", [placeholder(10, "div:text_child_contains('x')")]),
                unit(3, "<i>A</i>", [placeholder(11, '[["DIV",0,{}]]')]),
                unit(4, "<i>A</i>", [placeholder(12, "q")]),
                unit(5, "<i>A</i>", [placeholder(13, "#nowhere")]),
                unit(6, "<i>A</i>", [placeholder(14, "div:has(p)")]),
                unit(7, "<i>A</i>", [placeholder(15, "   ")]),
            ],
        )
        self.assertEqual(html, page)
        self.assertEqual(report["injected"], [])
        reasons = {s["action_id"]: s["reason"] for s in report["skipped"]}
        self.assertRegex(reasons[1], "popup or overlay")
        self.assertRegex(reasons[2], "syntax only the browser tag supports")
        self.assertRegex(reasons[3], "visual-picker path")
        self.assertRegex(reasons[4], "<input>")
        self.assertRegex(reasons[5], "nothing on the page matches")
        self.assertRegex(reasons[6], "syntax only the browser tag supports")
        self.assertRegex(reasons[7], "has no selector")

    def test_an_attribute_selector_is_not_a_picker_path(self):
        html, report = inject_units('<div data-slot="a">x</div>', [unit(1, "<i>A</i>", [placeholder(10, '[data-slot="a"]')])])
        self.assertEqual(html, '<div data-slot="a"><i>A</i></div>')

    def test_nested_placeholders_the_one_filled_first_wins(self):
        page = "<div id=outer><div id=inner>x</div></div>"
        outer = unit(1, "<i>O</i>", [placeholder(10, "#outer")])
        inner = unit(2, "<i>I</i>", [placeholder(11, "#inner")])
        html, report = inject_units(page, [outer, inner])
        self.assertEqual(html, "<div id=outer><i>O</i></div>")
        self.assertEqual(report["injected"], [{"action_id": 1, "placeholder_id": 10}])
        self.assertRegex(report["skipped"][0]["reason"], "filled first")
        # Ordered the other way, the inner fills and the outer must leave it alone.
        html, _ = inject_units(page, [unit(1, "<i>O</i>", outer.placeholders, 2), unit(2, "<i>I</i>", inner.placeholders, 1)])
        self.assertEqual(html, "<div id=outer><div id=inner><i>I</i></div></div>")

    def test_an_empty_placeholder_keeps_its_closing_tag(self):
        html, _ = inject_units('<div id="hero"></div><p>after</p>', [unit(1, "<i>A</i>", [placeholder(10, "#hero")])])
        self.assertEqual(html, '<div id="hero"><i>A</i></div><p>after</p>')

    def test_an_implicitly_closed_placeholder(self):
        html, _ = inject_units("<ul><li id=a>one<li>two</ul>", [unit(1, "<i>A</i>", [placeholder(10, "#a")])])
        self.assertEqual(html, "<ul><li id=a><i>A</i><li>two</ul>")

    def test_the_page_is_read_as_a_browser_builds_it(self):
        def fill(page):
            return inject_units(page, [unit(1, "<i>A</i>", [placeholder(10, "#hero")])])[0]

        self.assertEqual(fill('<pre>code <span id="hero">x</span></pre>'), '<pre>code <span id="hero"><i>A</i></span></pre>')
        self.assertEqual(
            fill('<noscript><div id="hero">old</div></noscript><div id="hero">live</div>'),
            '<noscript><div id="hero">old</div></noscript><div id="hero"><i>A</i></div>',
        )
        self.assertEqual(
            fill('<textarea><div id="hero">typed</div></textarea><div id="hero">live</div>'),
            '<textarea><div id="hero">typed</div></textarea><div id="hero"><i>A</i></div>',
        )

    def test_allocate_asks_once_per_placeholder(self):
        asked = []

        def resolve(p):
            # A string would be the reason it is nothing here; a target is anything else.
            asked.append(p.id)
            return SimpleNamespace(id=p.id)

        p = placeholder(10, "#x", units_count_max=3)
        filled, skipped = allocate([unit(1, "a", [p]), unit(2, "b", [p])], resolve)
        self.assertEqual(asked, [10])
        self.assertEqual([u.action_id for u in filled[0].units], [1, 2])
        self.assertEqual(skipped, [])

    def test_open_tag_end(self):
        page = """<div title="a>b" x='>'>y</div>"""
        self.assertEqual(open_tag_end(page, 0, len(page)), page.index("y"))


class TestMarkedForTheTag(unittest.TestCase):
    def test_each_unit_is_one_element_carrying_its_marks(self):
        html, _ = inject_units('<div id="hero">Default</div>', [unit(88, "<b>Offer</b>", [placeholder(10, "#hero")])], mark=True)
        self.assertEqual(html, '<div id="hero"><b data-pz-action="88" data-pz-order="999">Offer</b></div>')
        html, _ = inject_units('<div id="hero">Default</div>', [unit(5, "just text", [placeholder(10, "#hero")], 3)], mark=True)
        self.assertEqual(html, '<div id="hero"><font data-pz-action="5" data-pz-order="3">just text</font></div>')

    def test_a_replace_placeholder_is_hidden_not_removed(self):
        p = placeholder(10, "#hero", where="replace", add_elem="div")
        html, _ = inject_units('<div id="hero">Default</div>', [unit(7, "a <b>b</b>", [p])], mark=True)
        self.assertEqual(html, '<div data-pz-action="7" data-pz-order="999">a <b>b</b></div><div id="hero" style="display:none">Default</div>')


class TestRenderAction(unittest.TestCase):
    CONTENT = ActionContent(id=7, content_type="text/html", param="html", begin='<div class="x-${action_id}">', end="</div>")

    def test_begin_data_end_and_the_action_id(self):
        self.assertEqual(render_action(self.CONTENT, {"html": "Hello"}), ('<div class="x-7">Hello</div>', None))
        self.assertEqual(render_action(self.CONTENT, None), ('<div class="x-7"></div>', None))

    def test_templates_need_the_tag(self):
        template = ActionContent(id=7, content_type="text/html", param="html", begin='<div class="$responsive">', end="</div>")
        self.assertRegex(render_action(template, {"html": "x"})[1], "template")
        self.assertEqual(render_action(template, {"html": "x"}, templates=True), ('<div class="$responsive">x</div>', None))
        self.assertRegex(render_action(ActionContent(1, "text/html", "html", "<i ontplready=go()>", "</i>"), {})[1], "template")

    def test_what_cannot_be_rendered_on_a_server(self):
        self.assertRegex(render_action(ActionContent(7, "text/html", "html", "<b>${user:name}</b>", ""), {})[1], "client-side substitution")
        self.assertRegex(render_action(ActionContent(7, "application/json", "html", "", ""), {})[1], "not HTML")
        self.assertRegex(render_action(ActionContent(7, "", "html", "", ""), {})[1], "content type none")
        self.assertRegex(render_action(ActionContent(7, "text/html", "", "x", ""), {})[1], "no content")
        self.assertRegex(render_action(ActionContent(7, "text/html", "html", "  ", ""), {"html": " "})[1], "empty")


# -- the catalog ---------------------------------------------------------------

ACTION_ROWS = [
    {"id": 88, "content_type": "text/html", "content_param": "html", "content_begin": "<b>Offer ", "content_end": "</b>", "placeholders": [10], "placeholder_order": None},
    {"id": 89, "content_type": "text/html", "content_param": "html", "content_begin": '<div class="$popup">x</div>', "content_end": "", "placeholders": [], "placeholder_order": None},
    {"id": 90, "content_type": "text/html", "content_param": "html", "content_begin": '<div class="$responsive">widget</div>', "content_end": "", "placeholders": [11], "placeholder_order": 3},
]


class FakeClient:
    """Answers the two content requests injection makes, and counts them."""

    def __init__(self, placement_columns=True, fail=None):
        self.calls = []
        self.placement_columns = placement_columns
        self.fail = fail
        self.lock = threading.Lock()

    def actions(self, ids):
        with self.lock:
            self.calls.append(("actions", list(ids)))
        if self.fail:
            raise self.fail
        return [dict(row) for row in ACTION_ROWS if row["id"] in ids]

    def placeholders(self, ids, columns):
        with self.lock:
            self.calls.append(("placeholders", list(ids), list(columns)))
        if not self.placement_columns and "html_change" in columns:
            raise BadRequestError("400 bad request: Requested column doesn't exist: html_change")
        rows = [
            {"id": 10, "name": "hero", "html_id": "#hero", "units_count_max": 1, "html_change": "{ae_where:'after', add_elem:'div'}"},
            {"id": 11, "name": "recs", "html_id": "#recs", "units_count_max": 1},
        ]
        return [{k: v for k, v in row.items() if k in columns} for row in rows if row["id"] in ids]


class FakeAsyncClient:
    def __init__(self, sync):
        self.sync = sync

    async def actions(self, ids):
        await asyncio.sleep(0)
        return self.sync.actions(ids)

    async def placeholders(self, ids, columns):
        await asyncio.sleep(0)
        return self.sync.placeholders(ids, columns)


def decided(version=3, actions=None):
    return SimpleNamespace(cache_version=version, actions=actions if actions is not None else [{"id": 88, "data": {"html": "for you"}}, {"id": 89}, {"id": 90}])


class TestContentCatalog(unittest.TestCase):
    def test_units_and_what_cannot_become_one(self):
        client = FakeClient()
        units, skipped = ContentCatalog().units(client, decided())
        self.assertEqual([(u.action_id, u.html, u.order) for u in units], [(88, "<b>Offer for you</b>", 999)])
        self.assertEqual(units[0].placeholders[0], Placeholder(id=10, name="hero", html_id="#hero", where="after", add_elem="div"))
        self.assertEqual({s["action_id"] for s in skipped}, {89, 90})
        self.assertTrue(all("template" in s["reason"] for s in skipped))

    def test_with_the_tag_templates_become_units(self):
        units, skipped = ContentCatalog().units(FakeClient(), decided(), templates=True)
        self.assertEqual([u.action_id for u in units], [88, 89, 90])
        page = '<div id="hero">Default</div><div id="recs"></div>'
        html, report = inject_units(page, units, mark=True)
        self.assertEqual(
            html,
            '<div id="hero">Default</div><b data-pz-action="88" data-pz-order="999">Offer for you</b>'
            '<div id="recs"><div data-pz-action="90" data-pz-order="3" class="$responsive">widget</div></div>',
        )
        self.assertRegex(report["skipped"][0]["reason"], "popup or overlay")

    def test_cached_by_cache_version(self):
        client = FakeClient()
        catalog = ContentCatalog()
        catalog.units(client, decided(3))
        catalog.units(client, decided(3))
        self.assertEqual(len(client.calls), 2, "the second page asks nothing")
        catalog.units(client, decided(4))
        self.assertEqual(len(client.calls), 4, "a new configuration is fetched again")

    def test_an_action_the_endpoint_did_not_return(self):
        units, skipped = ContentCatalog().units(FakeClient(), decided(actions=[{"id": 77}]))
        self.assertEqual(units, [])
        self.assertEqual(skipped, [{"action_id": 77, "reason": "the actions endpoint did not return this action"}])

    def test_bounded(self):
        client = FakeClient()
        catalog = ContentCatalog(max_cached=1)
        catalog.units(client, decided())
        self.assertEqual(len(catalog._actions), 1)
        self.assertEqual(len(catalog._placeholders), 1)

    def test_a_server_without_the_placement_columns(self):
        client = FakeClient(placement_columns=False)
        catalog = ContentCatalog()
        units, _ = catalog.units(client, decided())
        self.assertEqual(units[0].placeholders[0].where, "inside", "every placeholder fills from inside")
        self.assertEqual([c[2] for c in client.calls if c[0] == "placeholders"], [["id", "name", "html_id", "units_count_max", "html_change", "style_override_empty", "style_override_occupied"], ["id", "name", "html_id", "units_count_max"]])
        catalog.units(client, decided(5))
        self.assertEqual(client.calls[-1][2], ["id", "name", "html_id", "units_count_max"], "and stops asking for them")

    def test_other_failures_reach_the_caller(self):
        with self.assertRaises(TransportError):
            ContentCatalog().units(FakeClient(fail=TransportError("down")), decided())

    def test_threads_share_one_catalog(self):
        client = FakeClient()
        catalog = ContentCatalog()
        results, errors = [], []

        def run():
            try:
                results.append([u.action_id for u in catalog.units(client, decided())[0]])
            except Exception as exc:  # pragma: no cover - the failure is the assertion below
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(results, [[88]] * 8)

    def test_async(self):
        sync = FakeClient(placement_columns=False)
        catalog = ContentCatalog()

        async def run():
            return await asyncio.gather(*(catalog.aunits(FakeAsyncClient(sync), decided(), templates=True) for _ in range(3)))

        results = asyncio.run(run())
        self.assertEqual([[u.action_id for u in units] for units, _ in results], [[88, 89, 90]] * 3)
        self.assertEqual(results[0][0][0].placeholders[0].where, "inside")


if __name__ == "__main__":
    unittest.main()
