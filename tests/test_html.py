"""The page as a browser reads it, and the selector subset - no network.

Every element's offsets must be exact: injection splices into the original
text at them. Each test names the parsing rule it holds.
"""

from __future__ import annotations

import unittest

from personyze._html import SelectorError, compile_selector, parse


def found(page, selector):
    """The source of the element ``selector`` finds, or None."""
    element = parse(page).query_selector(selector)
    return None if element is None else page[element.start : element.end]


class TestOffsets(unittest.TestCase):
    def test_start_open_end_close_start_end(self):
        page = '<p>x</p><div id="a" class=b>text <i>in</i></div>tail'
        element = parse(page).query_selector("#a")
        self.assertEqual(page[element.start : element.open_end], '<div id="a" class=b>')
        self.assertEqual(page[element.close_start : element.end], "</div>")
        self.assertEqual(page[element.open_end : element.close_start], "text <i>in</i>")

    def test_a_quoted_gt_does_not_end_the_tag(self):
        page = """<div title="a>b" data-x='c>d' id=x>y</div>"""
        element = parse(page).query_selector("#x")
        self.assertEqual(page[element.start : element.open_end], """<div title="a>b" data-x='c>d' id=x>""")
        self.assertEqual(element.attrs["title"], "a>b")

    def test_void_elements_have_no_content(self):
        page = '<img src=a.png id=i><br><p id=p>after</p>'
        img = parse(page).query_selector("#i")
        self.assertEqual((img.end, img.close_start), (img.open_end, None))
        self.assertEqual(found(page, "img + br + p"), "<p id=p>after</p>")

    def test_unclosed_at_eof_ends_at_eof(self):
        page = "<div id=a><span>open"
        self.assertEqual(found(page, "#a"), page)
        self.assertIsNone(parse(page).query_selector("#a").close_start)

    def test_eof_inside_a_tag_drops_it(self):
        self.assertIsNone(found('<div id="a" title="unterminated', "#a"))
        self.assertIsNone(found("<p>x</p><div id=a", "#a"))

    def test_attributes_lowercased_first_wins_entities_decoded(self):
        element = parse('<DIV ID=one id=two Data-X="a&amp;b" hidden>').query_selector("div")
        self.assertEqual(element.attrs, {"id": "one", "data-x": "a&b", "hidden": ""})
        self.assertEqual(element.tag, "div")


class TestImpliedEnds(unittest.TestCase):
    def test_li_closes_li(self):
        page = "<ul><li>a<li id=b>b<li>c</ul>"
        self.assertEqual(found(page, "#b"), "<li id=b>b")
        self.assertEqual(found(page, "ul > li:nth-child(3)"), "<li>c")

    def test_nested_list_li_does_not_close_the_outer(self):
        page = "<ul><li id=outer>a<ul><li>b<li>c</ul></li></ul>"
        self.assertEqual(found(page, "#outer"), "<li id=outer>a<ul><li>b<li>c</ul></li>")

    def test_block_closes_p(self):
        page = "<p id=p>one<div id=d>x</div>"
        self.assertEqual(found(page, "#p"), "<p id=p>one")
        self.assertEqual(found(page, "p + div"), "<div id=d>x</div>")

    def test_inline_stays_in_p(self):
        self.assertEqual(found("<p id=p>a <span>b</span> c</p>", "#p"), "<p id=p>a <span>b</span> c</p>")

    def test_dt_dd(self):
        page = "<dl><dt>t<dd id=d>d<dt>u</dl>"
        self.assertEqual(found(page, "#d"), "<dd id=d>d")

    def test_option_optgroup(self):
        page = "<select><optgroup id=g><option>a<option id=b>b<optgroup>x</select>"
        self.assertEqual(found(page, "#b"), "<option id=b>b")
        self.assertEqual(found(page, "#g"), "<optgroup id=g><option>a<option id=b>b")

    def test_table_rows_cells_sections(self):
        page = "<table><thead><tr><th>h</thead><tbody id=body><tr><td>1<td id=c>2<tr><td>3</table><p>after"
        self.assertEqual(found(page, "#c"), "<td id=c>2")
        self.assertEqual(found(page, "#body"), "<tbody id=body><tr><td>1<td id=c>2<tr><td>3")
        self.assertEqual(found(page, "tbody > tr:last-child > td"), "<td>3")
        self.assertEqual(found(page, "table + p"), "<p>after")

    def test_heading_closes_heading(self):
        self.assertEqual(found("<h1 id=a>one<h2>two", "#a"), "<h1 id=a>one")

    def test_ruby(self):
        self.assertEqual(found("<ruby>漢<rp>(<rt id=t>kan<rp>)</ruby>", "#t"), "<rt id=t>kan")

    def test_body_closes_an_unclosed_head(self):
        page = "<html><head><title>T</title><body><div id=d>x</div></body></html>"
        self.assertEqual(found(page, "html > body > #d"), "<div id=d>x</div>")


class TestEndTags(unittest.TestCase):
    def test_a_stray_end_tag_is_ignored(self):
        page = "<div id=a>x</span>y</div>"
        self.assertEqual(found(page, "#a"), page)

    def test_an_end_tag_does_not_reach_out_of_a_table_cell(self):
        page = "<div id=a><table><tr><td id=c>x</div>y</td></tr></table>z</div>"
        self.assertEqual(found(page, "#c"), "<td id=c>x</div>y</td>")
        self.assertEqual(found(page, "#a"), page)

    def test_end_tag_closes_what_is_open_inside(self):
        page = "<div id=a><span><b>x</div><p id=p>"
        self.assertEqual(found(page, "#a"), "<div id=a><span><b>x</div>")
        self.assertEqual(found(page, "div + p"), "<p id=p>")

    def test_any_heading_end_closes_a_heading(self):
        self.assertEqual(found("<h2 id=h>x</h3>y", "#h"), "<h2 id=h>x</h3>")


class TestTextAndComments(unittest.TestCase):
    def test_raw_text_elements_hold_text(self):
        for tag in ("script", "style", "noscript", "textarea", "title", "xmp", "iframe"):
            page = '<{0}><div id="x">not an element</div></{0}><div id="x">live</div>'.format(tag)
            self.assertEqual(found(page, "#x"), '<div id="x">live</div>', tag)

    def test_raw_text_ends_only_at_its_own_end_tag(self):
        page = '<script>if (a</b) x = "</scripty>";</script ><p id=p>'
        self.assertEqual(found(page, "script + p"), "<p id=p>")
        self.assertEqual(found(page, "script"), '<script>if (a</b) x = "</scripty>";</script >')

    def test_pre_holds_elements(self):
        self.assertEqual(found('<pre>code <span id="hero">x</span></pre>', "#hero"), '<span id="hero">x</span>')

    def test_comments(self):
        for comment in ("<!-- <div id=x> -->", "<!---->", "<!-->", "<!--->", "<!-- a --!>", "<!DOCTYPE html>", "<?xml version=1?>", "</ div id=x>"):
            page = comment + "<div id=x>real</div>"
            self.assertEqual(found(page, "#x"), "<div id=x>real</div>", comment)

    def test_an_unclosed_comment_runs_to_the_end(self):
        self.assertIsNone(found("<!-- <div id=x>real</div>", "#x"))

    def test_lt_that_starts_nothing_is_text(self):
        page = "<p id=p>a < b and 1<2 </p>"
        self.assertEqual(found(page, "#p"), page)
        self.assertEqual(parse(page).query_selector("#p").children[0].data, "a < b and 1<2 ")

    def test_empty_end_tag_is_dropped(self):
        self.assertEqual(found("<p id=p>a</>b</p>", "#p"), "<p id=p>a</>b</p>")


class TestForeignAndTemplate(unittest.TestCase):
    def test_svg_self_closing(self):
        page = '<svg><path id="p"/><circle id="c"/></svg><div id=after>z</div>'
        self.assertEqual(found(page, "svg > #c"), '<circle id="c"/>')
        self.assertEqual(found(page, "svg + div"), "<div id=after>z</div>")

    def test_an_unquoted_value_takes_the_slash(self):
        # As in a browser: `id=p/` is the id "p/", and the tag is not self-closing.
        element = parse("<svg><path id=p/><circle/></svg>").query_selector("path")
        self.assertEqual(element.attrs["id"], "p/")

    def test_html_breaks_out_of_svg(self):
        page = "<svg><g><div id=d>x</div></svg>"
        document = parse(page)
        self.assertIsNone(document.query_selector("svg div"))
        self.assertIsNotNone(document.query_selector("svg + div, svg ~ div"))

    def test_template_contents_are_never_matched(self):
        page = "<template><i id=t>x</i></template><i id=t>live</i>"
        self.assertEqual(found(page, "#t"), "<i id=t>live</i>")


class TestSelectors(unittest.TestCase):
    PAGE = (
        '<html><body><div id="main" class="a b"><p class="x">1</p><p class="x y" lang="en-US">2</p>'
        '<span data-k="Val">3</span><p>4</p></div><section><p id="last">5</p></section></body></html>'
    )

    def q(self, selector):
        element = parse(self.PAGE).query_selector(selector)
        return None if element is None else self.PAGE[element.open_end : element.close_start or element.end]

    def test_type_id_class_universal(self):
        self.assertEqual(self.q("P"), "1")
        self.assertEqual(self.q("#last"), "5")
        self.assertEqual(self.q(".x.y"), "2")
        self.assertEqual(self.q("div.a.b > *:nth-child(3)"), "3")
        self.assertIsNone(self.q("#LAST"))

    def test_attribute_operators(self):
        self.assertEqual(self.q("[data-k]"), "3")
        self.assertEqual(self.q('[data-k="Val"]'), "3")
        self.assertIsNone(self.q("[data-k=val]"))
        self.assertEqual(self.q("[data-k=val i]"), "3")
        self.assertEqual(self.q("[data-k=Val s]"), "3")
        self.assertEqual(self.q("[class~=y]"), "2")
        self.assertEqual(self.q("[lang|=en]"), "2")
        self.assertEqual(self.q("[data-k^=V]"), "3")
        self.assertEqual(self.q("[data-k$='al']"), "3")
        self.assertEqual(self.q("[data-k*=a]"), "3")
        self.assertIsNone(self.q("[data-k^='']"))

    def test_combinators(self):
        self.assertEqual(self.q("body p"), "1")
        self.assertEqual(self.q("section > p"), "5")
        self.assertEqual(self.q("p.x + p"), "2")
        self.assertEqual(self.q("span ~ p"), "4")
        self.assertEqual(self.q("div + section p"), "5")
        self.assertIsNone(self.q("span + section"))

    def test_lists_take_the_first_in_document_order(self):
        self.assertEqual(self.q("#last, span, p.y"), "2")

    def test_structural_pseudo_classes(self):
        self.assertEqual(self.q("p:first-child"), "1")
        self.assertEqual(self.q("div > :last-child"), "4")
        self.assertEqual(self.q("p:only-child"), "5")
        self.assertEqual(self.q("div > p:last-of-type"), "4")
        self.assertEqual(self.q("div > span:first-of-type:only-of-type"), "3")
        self.assertEqual(self.q("div > p:nth-of-type(2)"), "2")
        self.assertEqual(self.q("div > p:nth-last-of-type(1)"), "4")
        self.assertEqual(self.q("div > :nth-child(even)"), "2")
        self.assertEqual(self.q("div > :nth-child(odd):not(:first-child)"), "3")
        self.assertEqual(self.q("div > :nth-child(-n+ 2):nth-last-child(3)"), "2")
        self.assertEqual(self.q("div > :nth-child( 2n + 4 )"), "4")
        self.assertEqual(self.q("div > :nth-last-child(4)"), "1")
        self.assertIsNotNone(parse(self.PAGE).query_selector("html:root"))
        self.assertEqual(found("<i></i><b><!--c--></b><u> </u>", ":empty + :empty"), "<b><!--c--></b>")

    def test_not_is_where(self):
        self.assertEqual(self.q("p:not(.x)"), "4")
        self.assertEqual(self.q("p:not(.x, :only-child)"), "4")
        self.assertIsNone(self.q("p:not(.x, :last-child)"))
        self.assertEqual(self.q(":is(span, section) > p"), "5")
        self.assertEqual(self.q("div :where(span)"), "3")
        self.assertEqual(self.q("p:not(div > p)"), "5")

    def test_escapes_in_names(self):
        self.assertEqual(found('<div id="a:b">x</div>', r"#a\:b"), '<div id="a:b">x</div>')
        self.assertEqual(found('<div class="1col">x</div>', r".\31 col"), '<div class="1col">x</div>')
        self.assertEqual(found('<div class="1col">x</div>', ".1col"), '<div class="1col">x</div>')

    def test_devtools_copy_selector(self):
        page = '<body><div id="page"><div class="main_panel"><div>a</div><div><span id=t>b</span></div></div></div></body>'
        self.assertEqual(found(page, "#page > div.main_panel > div:nth-child(2) > span"), "<span id=t>b</span>")

    def test_outside_the_subset_raises(self):
        for selector in (
            "div:has(p)",
            "a:hover",
            "p::before",
            "div:text_child_contains('x')",
            "nav a:limit(2)",
            "div::parent",
            "svg|rect",
            "[ns|attr]",
            "div:nth-child(2n of .x)",
            "",
            "div >",
            ", p",
            "div > > p",
            "[x=",
            ":not(",
        ):
            with self.assertRaises(SelectorError, msg=selector):
                compile_selector(selector)


if __name__ == "__main__":
    unittest.main()
