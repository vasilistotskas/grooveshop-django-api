import unittest
from html.parser import HTMLParser
from unittest.mock import patch

from hypothesis import given
from hypothesis import strategies as st

from core.utils.sanitize import (
    BLOG_POST_MIDDLE_SLOT,
    BUILDER_SLOT_ATTR,
    _VisibleContent,
    drop_empty_headings,
    empty_builder_slots,
    has_visible_content,
    hides_content,
    is_allowed_embed_url,
    lost_content,
    sanitize_html,
)


class TestDropEmptyHeadings(unittest.TestCase):
    def test_drops_the_heading_the_editor_left_behind(self):
        # As stored on webside's power bank description.
        html = '<p>a</p>\n<h2 id="πόσο"></h2>\n<p>b</p>'

        self.assertEqual(drop_empty_headings(html), "<p>a</p>\n<p>b</p>")

    def test_drops_a_heading_holding_only_formatting_and_space(self):
        html = "<h3><span><strong>&nbsp;</strong></span><br></h3><p>a</p>"

        self.assertEqual(drop_empty_headings(html), "<p>a</p>")

    def test_keeps_a_heading_with_text(self):
        html = '<h2 id="a"><span style="font-size: 14pt;">Τίτλος</span></h2>'

        self.assertEqual(drop_empty_headings(html), html)

    def test_keeps_a_heading_holding_an_image(self):
        html = '<h2><img src="https://static.example/a.png"></h2>'

        self.assertEqual(drop_empty_headings(html), html)

    def test_keeps_a_heading_a_style_or_class_hides(self):
        for html in (
            '<h2><span class="sr-only">Τίτλος</span></h2>',
            '<h2><span style="display:none">Τίτλος</span></h2>',
        ):
            with self.subTest(html=html):
                self.assertEqual(drop_empty_headings(html), html)

    def test_reads_each_heading_on_its_own(self):
        html = "<h2></h2><h3>Τίτλος</h3><h4> </h4>"

        self.assertEqual(drop_empty_headings(html), "<h3>Τίτλος</h3>")

    def test_an_empty_heading_is_not_content_the_save_refuses(self):
        self.assertEqual(lost_content('<h2 id="a"></h2><p>b</p>'), [])


class TestSanitizeHtmlEmbeds(unittest.TestCase):
    def test_keeps_tinymce_youtube_embed(self):
        html = (
            '<p><iframe src="https://www.youtube.com/embed/abc123" '
            'width="560" height="314" allowfullscreen="allowfullscreen">'
            "</iframe></p>"
        )
        self.assertEqual(sanitize_html(html), html)

    def test_keeps_vimeo_and_nocookie_embeds(self):
        for src in (
            "https://player.vimeo.com/video/123",
            "https://www.youtube-nocookie.com/embed/abc123",
        ):
            with self.subTest(src=src):
                self.assertIn(
                    f'src="{src}"',
                    sanitize_html(f'<iframe src="{src}"></iframe>'),
                )

    def test_strips_src_of_non_embed_origin(self):
        cleaned = sanitize_html('<iframe src="https://evil.example/"></iframe>')
        self.assertEqual(cleaned, "<iframe></iframe>")

    def test_strips_srcdoc_and_event_handlers(self):
        cleaned = sanitize_html(
            '<iframe src="https://www.youtube.com/embed/x" '
            'srcdoc="<script>alert(1)</script>" onload="alert(1)"></iframe>'
        )
        self.assertNotIn("srcdoc", cleaned)
        self.assertNotIn("onload", cleaned)
        self.assertIn('src="https://www.youtube.com/embed/x"', cleaned)


class TestIsAllowedEmbedUrl(unittest.TestCase):
    def test_rejects_lookalike_and_non_https_urls(self):
        for src in (
            "https://www.youtube.com.evil.example/embed/x",
            "https://evil.example/?u=https://www.youtube.com",
            "https://www.youtube.com@evil.example/embed/x",
            "http://www.youtube.com/embed/x",
            "//www.youtube.com/embed/x",
            "/embed/x",
            "javascript:alert(1)",
            "",
        ):
            with self.subTest(src=src):
                self.assertFalse(is_allowed_embed_url(src))

    def test_accepts_listed_origin_case_insensitively(self):
        self.assertTrue(is_allowed_embed_url("https://WWW.YouTube.com/embed/x"))


class TestSanitizeHtmlStyleResidue(unittest.TestCase):
    def test_drops_custom_properties_a_browser_extension_left(self):
        cleaned = sanitize_html(
            '<span style="color: #3364ff; --darkreader-inline-color: #75a0ff;'
            ' text-decoration: underline;" data-darkreader-inline-color="">'
            "x</span>"
        )

        self.assertEqual(
            cleaned,
            '<span style="color: #3364ff; text-decoration: underline;">x'
            "</span>",
        )

    def test_a_style_of_only_custom_properties_is_dropped(self):
        self.assertEqual(
            sanitize_html('<p style="--darkreader-inline-color: red;">x</p>'),
            "<p>x</p>",
        )

    def test_a_leading_custom_property_is_dropped_too(self):
        self.assertEqual(
            sanitize_html('<p style="--a: 1; margin: 0">x</p>'),
            '<p style="margin: 0;">x</p>',
        )

    def test_a_style_without_one_is_left_as_written(self):
        html = '<p style="text-align: center">x</p>'

        self.assertEqual(sanitize_html(html), html)


class TestSanitizeHtmlTypography(unittest.TestCase):
    """A store's typeface and type size are its theme's, not the text's."""

    def test_drops_the_typeface_and_size_pasted_text_carries(self):
        # Webside's post 82: Arial at 14pt drew the body at 18.7 px.
        self.assertEqual(
            sanitize_html(
                '<p style="font-family: arial; font-size: 14pt;'
                ' color: #333; text-align: justify">x</p>'
            ),
            '<p style="color: #333; text-align: justify;">x</p>',
        )

    def test_drops_the_font_shorthand_and_word_properties(self):
        self.assertEqual(
            sanitize_html(
                '<span style="font: 12px/1.5 Roboto; mso-ansi-language: EL;'
                " MSO-BIDI-FONT-FAMILY: 'Times'; margin-left: 4px\">x</span>"
            ),
            '<span style="margin-left: 4px;">x</span>',
        )

    def test_keeps_properties_that_only_start_like_a_dropped_one(self):
        html = '<p style="font-weight: bold; font-style: italic">x</p>'

        self.assertEqual(sanitize_html(html), html)

    def test_a_style_of_only_typography_is_dropped(self):
        self.assertEqual(
            sanitize_html('<summary style="font-size: 15pt;">Q</summary>'),
            "<summary>Q</summary>",
        )

    def test_reads_a_semicolon_inside_a_url_or_a_string_as_part_of_it(self):
        self.assertEqual(
            sanitize_html(
                "<p style=\"background: url('a;b.png'); font-size: 9pt;"
                " content: ';'\">x</p>"
            ),
            "<p style=\"background: url('a;b.png'); content: ';';\">x</p>",
        )

    def test_drops_words_classes_and_keeps_the_authors(self):
        self.assertEqual(
            sanitize_html('<p class="MsoNormal intro">x</p>'),
            '<p class="intro">x</p>',
        )
        self.assertEqual(
            sanitize_html('<a class="msocomanchor" href="#c1">[1]</a>'),
            '<a rel="noopener noreferrer" href="#c1">[1]</a>',
        )

    def test_keeps_a_class_that_only_starts_like_words(self):
        html = '<p class="msonry-grid mso">x</p>'

        self.assertEqual(sanitize_html(html), html)

    def test_reads_a_comment_the_way_a_browser_does(self):
        # A browser skips a comment anywhere between tokens.
        for style in (
            "/**/font-size: 14pt; color: red",
            "font-size/**/: 14pt; color: red",
            "color: red; /* note */ font-family: arial",
            "color: red /* it's */; font-size: 14pt",
        ):
            with self.subTest(style=style):
                self.assertEqual(
                    sanitize_html(f'<p style="{style}">x</p>'),
                    '<p style="color: red;">x</p>',
                )

    def test_dropping_a_declaration_never_uncomments_another(self):
        self.assertEqual(
            sanitize_html(
                '<p style="font: /*; position: fixed; */ 12px a;'
                ' color: red">x</p>'
            ),
            '<p style="color: red;">x</p>',
        )

    def test_keeps_a_comment_mark_inside_a_string(self):
        html = "<p style=\"content: '/*'; color: red\">x</p>"

        self.assertEqual(sanitize_html(html), html)

    def test_drops_a_property_name_spelled_with_an_escape(self):
        self.assertEqual(
            sanitize_html(
                r'<p style="font-s\69ze: 14pt; \66ont-family: arial;'
                ' color: red">x</p>'
            ),
            '<p style="color: red;">x</p>',
        )

    def test_dropping_typography_is_not_content_the_save_refuses(self):
        self.assertEqual(
            lost_content(
                '<p class="MsoNormal" style="font-family: arial">x</p>'
            ),
            [],
        )


# Values each attribute can take, chosen so every branch of the policy is
# reached: kept as written, rewritten by the attribute filter, dropped by
# the filter, dropped by the allowlist, and ``rel`` that nh3 sets itself.
_ATTRIBUTE_VALUES = {
    "class": ["MsoNormal", "msocomanchor", "intro", "MsoNormal intro"],
    "style": [
        "color: red",
        "font-size: 14pt",
        "font-family: arial; color: red",
        "--darkreader-inline-color: #fff",
        "/* c */ font: 12px a; margin: 0",
    ],
    "rel": ["nofollow", "noopener noreferrer"],
    "href": ["#c1", "/p/1", "https://example.com/"],
    "src": [
        "https://www.youtube.com/embed/x",
        "https://evil.example/x",
        "/media/a.png",
    ],
    "id": ["_anchor_2"],
    "title": ["t"],
    "target": ["_blank"],
    "data-builder-slot": [BLOG_POST_MIDDLE_SLOT, "other"],
    "data-x": ["1"],
    "onclick": ["alert(1)"],
}
_TAGS = ["a", "p", "span", "img", "iframe", "div", "video"]


@st.composite
def _element(draw) -> str:
    tag = draw(st.sampled_from(_TAGS))
    names = draw(
        st.lists(st.sampled_from(sorted(_ATTRIBUTE_VALUES)), unique=True)
    )
    attributes = "".join(
        f' {name}="{draw(st.sampled_from(_ATTRIBUTE_VALUES[name]))}"'
        for name in names
    )
    return f"<{tag}{attributes}>x</{tag}>"


class TestSanitizeHtmlIsAFixedPoint(unittest.TestCase):
    """A second pass changes nothing, so ``normalise_rich_text`` settles in
    one run and a row is not rewritten on a save that edited nothing."""

    def test_a_link_whose_filter_drops_an_attribute_is_stable(self):
        for html in (
            '<a class="msocomanchor" id="_anchor_2" href="#_msocom_2">[1]</a>',
            '<a class="MsoX" rel="x" href="/a">b</a>',
            '<a href="/a" class="MsoX" title="t">b</a>',
            '<a style="font-size: 3px" href="/a" id="i">b</a>',
        ):
            with self.subTest(html=html):
                once = sanitize_html(html)

                self.assertEqual(sanitize_html(once), once)
                self.assertIn('rel="noopener noreferrer"', once)

    def test_replaces_the_rel_an_editor_typed(self):
        self.assertEqual(
            sanitize_html('<a href="/a" rel="nofollow">b</a>'),
            '<a href="/a" rel="noopener noreferrer">b</a>',
        )

    @given(st.lists(_element(), min_size=1, max_size=4))
    def test_any_markup_is_stable_after_one_pass(self, elements):
        once = sanitize_html("".join(elements))

        self.assertEqual(sanitize_html(once), once)


class _StartTag(HTMLParser):
    """The first element of a fragment: its tag and its attributes."""

    found: tuple[str, dict[str, str | None]] | None = None

    @classmethod
    def of(cls, html: str) -> tuple[str, dict[str, str | None]]:
        parser = cls()
        parser.feed(html)
        assert parser.found is not None
        return parser.found

    def handle_starttag(self, tag, attrs):
        self.found = self.found or (tag, dict(attrs))


class TestHasVisibleContent(unittest.TestCase):
    def test_empty_markup_shows_nothing(self):
        for html in (
            None,
            "",
            "<p></p>",
            "<p>&nbsp;</p>",
            "<p> &#160; </p>",
            "<p>&#x20;</p>",
            "<p>&#32;&#32;</p>",
            "<p>&#x0A;&#9;&nbsp;&#xa0;</p>",
            "<p>&#x20;<br>&#x20;</p>",
        ):
            with self.subTest(html=html):
                self.assertFalse(has_visible_content(html))

    def test_text_or_embedded_media_shows_something(self):
        for html in (
            "<p>a</p>",
            "text",
            "<p>&#x41;</p>",
            '<p><img src="a.png"></p>',
        ):
            with self.subTest(html=html):
                self.assertTrue(has_visible_content(html))

    def test_hidden_content_shows_nothing(self):
        for html in (
            "<p hidden>Draft</p>",
            '<div hidden=""><p>a</p><img src="a.png"></div>',
            "<div hidden><div>x</div></div><p>&nbsp;</p>",
        ):
            with self.subTest(html=html):
                self.assertFalse(has_visible_content(html))

    def test_a_hidden_element_does_not_count_itself(self):
        for html in (
            '<img hidden src="a.png">',
            '<img hidden="" src="a.png">',
            '<iframe hidden src="https://www.youtube.com/embed/x"></iframe>',
            '<p><img hidden src="a.png"></p>',
        ):
            with self.subTest(html=html):
                self.assertFalse(has_visible_content(html))

    def test_an_unhidden_sibling_of_a_hidden_element_counts(self):
        self.assertTrue(
            has_visible_content('<img hidden src="a.png"><img src="b.png">')
        )

    def test_visible_content_beside_hidden_content_counts(self):
        self.assertTrue(has_visible_content("<p hidden>a</p><p>b</p>"))
        self.assertTrue(
            has_visible_content('<div hidden><p>a</p></div><img src="a.png">')
        )

    def test_what_a_style_or_class_hides_shows_nothing(self):
        for html in (
            '<p style="display:none">a</p>',
            '<p style="display: none;">a</p>',
            '<p style="DISPLAY : NONE !important">a</p>',
            '<p style="color:red; visibility:hidden">a</p>',
            '<p style="visibility:collapse">a</p>',
            '<p style="content-visibility:hidden">a</p>',
            '<p style="opacity:0">a</p>',
            '<p style="opacity:.0">a</p>',
            '<p style="opacity:0%">a</p>',
            '<p style="display:/* x */none">a</p>',
            '<div class="note hidden"><img src="a.png"></div>',
            '<p class="invisible">a</p>',
            '<p class="opacity-0">a</p>',
            '<p class="sr-only">a</p>',
            '<p class="collapse">a</p>',
            '<img style="display:none" src="a.png">',
            (
                '<iframe style="display:none" '
                'src="https://www.youtube.com/embed/x"></iframe>'
            ),
            '<div style="display:none"><p>a</p></div><p>&nbsp;</p>',
            "<iframe>a</iframe>",
        ):
            with self.subTest(html=html):
                self.assertFalse(has_visible_content(html))

    def test_a_style_or_class_that_hides_nothing_shows_something(self):
        for html in (
            '<p style="display:block">a</p>',
            '<p style="opacity:0.5">a</p>',
            '<p style="visibility:visible">a</p>',
            "<p style=\"background-image:url('a;display:none')\">a</p>",
            '<p style="/* display:none */">a</p>',
            '<p class="hiddenish">a</p>',
            '<p class="md:hidden">a</p>',
            '<p style="display:none">a</p><p>b</p>',
        ):
            with self.subTest(html=html):
                self.assertTrue(has_visible_content(html))

    def test_it_reads_no_further_than_the_first_thing_shown(self):
        """A list of articles asks it of every one of them, in each language."""
        read: list[str] = []
        start = _VisibleContent.handle_starttag

        def counted(parser, tag, attrs):
            read.append(tag)
            return start(parser, tag, attrs)

        with patch.object(_VisibleContent, "handle_starttag", counted):
            shown = has_visible_content(
                "<p>&nbsp;</p><h2>a</h2>" + "<p>b</p>" * 9
            )

        self.assertTrue(shown)
        self.assertEqual(read, ["p", "h2"])

    def test_media_without_a_source_shows_nothing(self):
        for html in (
            "<img>",
            '<img src="" alt="a">',
            "<iframe></iframe>",
            '<p><iframe width="560"></iframe></p>',
        ):
            with self.subTest(html=html):
                self.assertFalse(has_visible_content(html))

    def test_media_with_a_source_shows_something(self):
        for html in (
            '<iframe src="https://www.youtube.com/embed/x"></iframe>',
            '<img src="a.png">',
        ):
            with self.subTest(html=html):
                self.assertTrue(has_visible_content(html))


_MARKER = f'<div {BUILDER_SLOT_ATTR}="{BLOG_POST_MIDDLE_SLOT}"></div>'


class TestHidesContent(unittest.TestCase):
    def test_what_hides_an_element_and_is_kept_on_save(self):
        for tag, attributes in (
            ("div", 'hidden=""'),
            ("div", 'hidden="until-found"'),
            ("p", 'style="display:none"'),
            ("p", 'style="color: red; DISPLAY : None !important"'),
            ("p", 'style="display/**/:none"'),
            ("p", 'style="visibility:hidden"'),
            ("p", 'style="visibility:collapse"'),
            ("p", 'style="content-visibility:hidden"'),
            ("p", 'style="opacity:0"'),
            ("p", 'style="opacity:.0"'),
            ("p", 'style="opacity: 0.0%"'),
            ("p", 'class="note hidden"'),
            ("p", 'class="invisible"'),
            ("p", 'class="collapse"'),
            ("p", 'class="opacity-0"'),
            ("p", 'class="sr-only"'),
            ("iframe", 'src="https://www.youtube.com/embed/x"'),
        ):
            with self.subTest(tag=tag, attributes=attributes):
                stored = _StartTag.of(
                    sanitize_html(f"<{tag} {attributes}>a</{tag}>")
                )

                self.assertTrue(hides_content(*stored))

    def test_what_a_reader_still_sees(self):
        for attributes in (
            "",
            'style="display:block; visibility:visible"',
            'style="opacity:0.5"',
            'style="opacity:1"',
            "style=\"background:url('display:none')\"",
            'class="overflow-hidden hidden-title"',
            'title="hidden"',
        ):
            with self.subTest(attributes=attributes):
                self.assertFalse(
                    hides_content(*_StartTag.of(f"<p {attributes}>a</p>"))
                )


class TestBuilderSlotMarker(unittest.TestCase):
    def test_empty_marker_is_kept_with_its_end_tag(self):
        html = f"<p>before</p>{_MARKER}<p>after</p>"

        self.assertEqual(lost_content(html), [])
        self.assertEqual(sanitize_html(html), html)
        self.assertEqual(empty_builder_slots(html), html)

    def test_padded_marker_is_accepted_and_emptied(self):
        for padding in (
            "&nbsp;",
            "<br>",
            "<br />",
            " \n\t ",
            " &nbsp; <br> ",
            "<p>&nbsp;</p>",
            "<p><br></p>",
            "<span></span>",
            "<p> </p><p><br></p>",
        ):
            with self.subTest(padding=padding):
                html = (
                    f"<p>a</p><div {BUILDER_SLOT_ATTR}="
                    f'"{BLOG_POST_MIDDLE_SLOT}">{padding}</div><p>b</p>'
                )
                self.assertEqual(lost_content(html), [])
                self.assertEqual(
                    empty_builder_slots(sanitize_html(html)),
                    f"<p>a</p>{_MARKER}<p>b</p>",
                )

    def test_marker_holding_text_or_heading_is_refused_and_emptied_on_normalise(
        self,
    ):
        for inner in (
            "hello",
            "<h2>Heading</h2>",
            "text<h2>Heading</h2>",
            "<div>nested</div>",
            '<img src="https://x.test/a.png">',
            '<p class="sr-only">hello</p>',
            '<p style="display:none">hello</p>',
        ):
            with self.subTest(inner=inner):
                html = (
                    f"<p>a</p><div {BUILDER_SLOT_ATTR}="
                    f'"{BLOG_POST_MIDDLE_SLOT}">{inner}</div><p>b</p>'
                )
                self.assertEqual(
                    lost_content(html), [f"<div {BUILDER_SLOT_ATTR}>"]
                )
                self.assertEqual(
                    empty_builder_slots(sanitize_html(html)),
                    f"<p>a</p>{_MARKER}<p>b</p>",
                )

    def test_self_closed_marker_before_content_is_refused(self):
        html = (
            f"<p>before</p>"
            f'<div {BUILDER_SLOT_ATTR}="{BLOG_POST_MIDDLE_SLOT}"/>'
            f"<p>after</p>"
        )

        self.assertEqual(lost_content(html), [f"<div {BUILDER_SLOT_ATTR}>"])

    def test_other_slot_value_or_non_div_tag_drops_attribute(self):
        cases = (
            (
                f'<div {BUILDER_SLOT_ATTR}="other">keep</div>',
                "<div>keep</div>",
            ),
            (
                f'<p {BUILDER_SLOT_ATTR}="{BLOG_POST_MIDDLE_SLOT}">keep</p>',
                "<p>keep</p>",
            ),
            (
                (
                    f'<span {BUILDER_SLOT_ATTR}="{BLOG_POST_MIDDLE_SLOT}">'
                    "keep</span>"
                ),
                "<span>keep</span>",
            ),
        )
        for html, expected in cases:
            with self.subTest(html=html):
                self.assertEqual(lost_content(html), [])
                self.assertEqual(sanitize_html(html), expected)

    def test_two_markers_are_both_kept_empty(self):
        html = (
            f"<p>a</p>"
            f'<div {BUILDER_SLOT_ATTR}="{BLOG_POST_MIDDLE_SLOT}">&nbsp;</div>'
            f"<p>b</p>"
            f'<div {BUILDER_SLOT_ATTR}="{BLOG_POST_MIDDLE_SLOT}"><br></div>'
            f"<p>c</p>"
        )

        self.assertEqual(lost_content(html), [])
        self.assertEqual(
            empty_builder_slots(sanitize_html(html)),
            f"<p>a</p>{_MARKER}<p>b</p>{_MARKER}<p>c</p>",
        )

    def test_nested_marker_is_kept_empty(self):
        html = (
            f"<div><p>a</p>"
            f'<div {BUILDER_SLOT_ATTR}="{BLOG_POST_MIDDLE_SLOT}">&nbsp;</div>'
            f"<p>b</p></div>"
        )

        self.assertEqual(lost_content(html), [])
        self.assertEqual(
            empty_builder_slots(sanitize_html(html)),
            f"<div><p>a</p>{_MARKER}<p>b</p></div>",
        )

    def test_editor_only_attributes_on_marker_are_stripped(self):
        html = (
            f'<div {BUILDER_SLOT_ATTR}="{BLOG_POST_MIDDLE_SLOT}" '
            'contenteditable="false" data-mce-selected="1">&nbsp;</div>'
        )

        self.assertEqual(lost_content(html), [])
        self.assertEqual(empty_builder_slots(sanitize_html(html)), _MARKER)
