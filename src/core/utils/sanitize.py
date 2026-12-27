"""The HTML policy for admin-authored rich text.

One allowlist, applied by ``core.fields.rich_text.RichTextField`` to
every rich-text column: product and category descriptions, blog bodies,
content pages, payment instructions and a pay way's confirmation note.
The storefront re-sanitises the
same markup on render, so this module decides what can be stored and
the storefront can only ever show less.

The allowlist covers everything the TinyMCE plugins enabled in
``settings.TINYMCE_DEFAULT_CONFIG`` emit. That was measured against the
bundled editor, not assumed: strikethrough is ``<s>``, a table carries
``border`` plus a ``<colgroup>`` of ``<col>`` widths, and a YouTube or
Vimeo link becomes an ``<iframe>``. Every one of those used to be
stripped on save while the editor kept showing it, so a post looked
right in the admin and lost its video on the storefront. When an editor
plugin is added, re-check what it emits against this list.

Pasted HTML is the other source, and TinyMCE keeps every attribute of
it. The allowlist takes the ones that mean something (``dir``, ``lang``,
``title``, list numbering); the rest is residue no reader sees.

Content that still falls outside the policy — pasted source, a video
file, an embed from another host, a ``javascript:`` link, or content
inside a ``data-builder-slot`` marker — is refused by ``lost_content``
at validation time instead of disappearing. Invisible residue
(``data-*``, ``aria-*``, event handlers) is normalised away.

The inside-the-article slot marker
(``<div data-builder-slot="blog-post-middle"></div>``) is kept on
``div`` for that single slot value and emptied on ``RichTextField``
saves by ``empty_builder_slots`` (via ``stored_rich_text``) so no
padding (``&nbsp;``, ``<br>``, empty paragraphs, whitespace) or stray
content is stored inside it. Builder rich text
(``src/builder/validation.py``) runs ``sanitize_html`` without
``empty_builder_slots``, so it does not empty markers. Visible content
inside a marker is refused as ``slot_marker_content`` by
``validate_rich_text``; placement rules (``slot_marker_nested``,
``slot_marker_repeated``, ``slot_marker_edge``) and the editor button
belong to the blog body alone (``src/blog/validators.py``).
"""

import re
from collections import Counter
from collections.abc import Callable, Mapping
from html.parser import HTMLParser
from urllib.parse import urljoin

import nh3

from core.utils.embeds import YOUTUBE_EMBED_ORIGINS, url_origin

# Origins an embedded ``<iframe>`` may point at: the players TinyMCE's
# ``media`` plugin emits for a pasted YouTube or Vimeo link. Must match
# ``EMBED_IFRAME_ORIGINS`` in the storefront's ``shared/utils/embeds.ts``,
# which re-sanitises the same markup and lists these origins in the CSP
# ``frame-src``.
EMBED_IFRAME_ORIGINS = YOUTUBE_EMBED_ORIGINS | {"https://player.vimeo.com"}

# The real pixel size of an uploaded image, written on save by
# ``core.utils.rich_text_images`` and read by the storefront. Allowed
# here so a later save keeps what it recomputes anyway.
NATURAL_WIDTH_ATTR = "data-natural-width"
NATURAL_HEIGHT_ATTR = "data-natural-height"

# Inside-the-article section marker placed by store staff in a blog post
# body and split on by the storefront. Only ``div`` with this exact
# value is kept; ``RichTextField`` saves empty it via
# ``stored_rich_text`` (builder rich text in ``src/builder/validation.py``
# does not).
BUILDER_SLOT_ATTR = "data-builder-slot"
BLOG_POST_MIDDLE_SLOT = "blog-post-middle"

ALLOWED_TAGS = {
    "a",
    "abbr",
    "b",
    "blockquote",
    "br",
    "caption",
    "code",
    "col",
    "colgroup",
    # FAQ items: the accordion plugin's <details class="mce-accordion">
    # with a <summary> question. Saved closed (TinyMCE
    # ``details_serialized_state``), so ``open`` is not allowed.
    "details",
    "div",
    "em",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "hr",
    "i",
    # Embedded video only: ``src`` is pinned to EMBED_IFRAME_ORIGINS by
    # ``_filter_attribute``, and ``srcdoc`` is never allowed.
    "iframe",
    "img",
    "li",
    "ol",
    "p",
    "pre",
    # TinyMCE's strikethrough.
    "s",
    # Sectioning content. The legal documents seeded into every tenant's
    # ContentPage rows wrap each clause in ``<section id="...">`` so the
    # table of contents has something to anchor to. Purely semantic —
    # nh3 keeps no behaviour with it.
    "section",
    "span",
    "strong",
    "sub",
    "summary",
    "sup",
    "table",
    "tbody",
    "td",
    "tfoot",
    "th",
    "thead",
    "tr",
    "u",
    "ul",
}

ALLOWED_ATTRIBUTES: dict[str, set[str]] = {
    # ``rel`` is kept only so ``_SET_ATTRIBUTES`` can overwrite it in place.
    "a": {"href", "rel", "title", "target"},
    "col": {"span"},
    "div": {BUILDER_SLOT_ATTR},
    "iframe": {
        "src",
        "width",
        "height",
        "title",
        "allow",
        "allowfullscreen",
        "frameborder",
        "loading",
        "referrerpolicy",
    },
    "img": {
        "src",
        "alt",
        "width",
        "height",
        "loading",
        NATURAL_WIDTH_ATTR,
        NATURAL_HEIGHT_ATTR,
    },
    # The lists plugin's "List properties": numbering that starts, runs
    # backwards or jumps is the author's content, not formatting.
    "li": {"value"},
    "ol": {"start", "reversed"},
    "table": {"border"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan", "scope"},
    # ``dir``/``lang`` arrive with nearly every paste (Google Docs, Word,
    # ChatGPT) and TinyMCE keeps them: they set text direction and tell
    # screen readers and hyphenation which language a run is in.
    # ``title`` is the tooltip. All three are plain text and inert.
    # ``hidden`` too: the editor already hides that content from the
    # author, and dropping it would show readers text nobody reviewed.
    "*": {"class", "dir", "hidden", "id", "lang", "style", "title"},
}

# Every link's ``rel``: the value an editor typed is replaced, never kept.
# Set through ``set_tag_attribute_values`` rather than nh3's ``link_rel``,
# so the output is a fixed point. ``link_rel`` drops any ``rel`` and
# appends a new one, and ammonia removes an attribute the
# ``attribute_filter`` drops with ``swap_remove``, which moves that last
# attribute into the gap: ``<a class="MsoX" href>`` came out as
# ``<a rel href>`` and, on the next pass, ``<a href rel>``. An allowed
# ``rel`` is overwritten where it stands, so once placed it stays.
_SET_ATTRIBUTES = {"a": {"rel": "noopener noreferrer"}}


def is_allowed_embed_url(src: str) -> bool:
    """True when ``src`` is an absolute https URL on an embed origin."""
    return url_origin(src) in EMBED_IFRAME_ORIGINS


# Declarations a stored ``style`` never keeps:
# - a CSS custom property (``--name: ...``): an author never writes one.
#   It is the residue of a browser extension (Dark Reader's
#   ``--darkreader-inline-color``, on most of webside's blog posts) that
#   was running when the text was copied into the editor.
# - the typeface and the type size (``font``, ``font-family``,
#   ``font-size``): a store's typography is its theme's. Text pasted from
#   Word or a web page arrives as ``font-family: arial; font-size: 14pt``,
#   which drew webside's post 82 at 18.7 px against the store's 20 px and
#   downloads another face mid-render.
# - Word's ``mso-*`` properties, which no browser reads.
# Colour, alignment and spacing are the author's and stay.
_DROPPED_PROPERTY = re.compile(
    r"--[\w-]+|font|font-family|font-size|mso-[\w-]+", re.IGNORECASE
)

# Word's paragraph and comment classes (``MsoNormal``, ``msocomanchor``),
# in the two shapes Word writes them, so a store's own ``msonry`` stays.
_WORD_CLASS = re.compile(r"Mso[A-Z]\w*|msocom\w+")


def _without_comments(style: str) -> str:
    """``style`` without its CSS comments, which a browser skips anywhere
    between tokens: ``font-size/**/: 14pt`` is a type size, and a comment
    can hold a ``;`` or a quote that is neither. A ``/*`` inside a string
    is text. An unclosed comment runs to the end, as a browser reads it."""
    if "/*" not in style:
        return style
    kept: list[str] = []
    quote = ""
    index = 0
    while index < len(style):
        char = style[index]
        if quote:
            if char == "\\" and index + 1 < len(style):
                kept.append(style[index : index + 2])
                index += 2
                continue
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif style.startswith("/*", index):
            end = style.find("*/", index + 2)
            if end == -1:
                break
            index = end + 2
            continue
        kept.append(char)
        index += 1
    return "".join(kept)


def _declarations(style: str) -> list[str]:
    """The declarations of an inline ``style``, split on the semicolons
    that end one: not those inside a string or a ``url(...)``."""
    declarations: list[str] = []
    depth = 0
    quote = ""
    start = 0
    escaped = False
    for index, char in enumerate(style):
        if escaped:
            escaped = False
        elif quote:
            if char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif char == ";" and depth == 0:
            declarations.append(style[start:index])
            start = index + 1
    declarations.append(style[start:])
    return [d.strip() for d in declarations if d.strip()]


def _is_dropped(declaration: str) -> bool:
    """Whether a declaration sets a property a stored style never keeps.
    A name written with a CSS escape (``font-s\69ze``) is dropped too: no
    property needs one, and a browser reads it as the name it spells."""
    name = declaration.split(":", 1)[0].strip()
    return "\\" in name or bool(_DROPPED_PROPERTY.fullmatch(name))


def _clean_style(style: str) -> str | None:
    """``style`` without its comments and the declarations
    ``_DROPPED_PROPERTY`` names. A style with neither stays exactly as
    written; one left empty is dropped with its attribute."""
    bare = _without_comments(style)
    declarations = _declarations(bare)
    kept = [d for d in declarations if not _is_dropped(d)]
    if len(kept) == len(declarations) and bare == style:
        return style
    return f"{'; '.join(kept)};" if kept else None


def _clean_class(classes: str) -> str | None:
    """``classes`` without Word's; an attribute left empty is dropped."""
    names = classes.split()
    kept = [name for name in names if not _WORD_CLASS.fullmatch(name)]
    if len(kept) == len(names):
        return classes
    return " ".join(kept) or None


def _filter_attribute(tag: str, attr: str, value: str) -> str | None:
    # nh3 cannot drop an element from an attribute filter, so an iframe
    # pointing elsewhere keeps only its inert attributes and renders
    # ``about:blank``. Validation refuses it before it gets that far.
    if tag == "iframe" and attr == "src" and not is_allowed_embed_url(value):
        return None
    if attr == BUILDER_SLOT_ATTR:
        return (
            value if tag == "div" and value == BLOG_POST_MIDDLE_SLOT else None
        )
    if attr == "style":
        return _clean_style(value)
    if attr == "class":
        return _clean_class(value)
    return value


VOID_ELEMENTS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "source",
        "track",
        "wbr",
    }
)
# Media that shows something only when it has something to load.
_SOURCE_ATTRIBUTES = {
    "img": "src",
    "iframe": "src",
    "embed": "src",
    "video": "src",
    "audio": "src",
    "source": "src",
    "object": "data",
}


# What hides an element from a reader and the policy keeps: declarations of
# its ``style``, and the storefront's own utility classes, which its
# stylesheet defines (Tailwind's) and its sanitiser keeps.
_HIDING_STYLE = re.compile(
    r"display:none|visibility:(hidden|collapse)|content-visibility:hidden"
    r"|opacity:(0+(\.0*)?|\.0+)%?",
)
_HIDING_CLASSES = frozenset(
    {"collapse", "hidden", "invisible", "opacity-0", "sr-only"}
)


def _conceals(attributes: Mapping[str, str | None]) -> bool:
    """Whether the ``hidden`` attribute, a hiding style or a hiding class
    keeps this element from a reader."""
    declarations = (
        "".join(declaration.lower().split()).removesuffix("!important")
        for declaration in _declarations(
            _without_comments(attributes.get("style") or "")
        )
    )
    return (
        "hidden" in attributes
        or not _HIDING_CLASSES.isdisjoint(
            (attributes.get("class") or "").split()
        )
        or any(map(_HIDING_STYLE.fullmatch, declarations))
    )


def hides_content(tag: str, attributes: Mapping[str, str | None]) -> bool:
    """Whether a reader never sees what this element holds: it is concealed
    (``_conceals``), or it is an ``<iframe>``, whose own text no browser
    shows. Text moved off the page or drawn in its background's colour is not
    looked for: no editor writes it by itself."""
    return tag == "iframe" or _conceals(attributes)


class _SomethingShows(Exception):
    """Ends the reading: nothing after it can change the answer."""


class _VisibleContent(HTMLParser):
    """Raises :class:`_SomethingShows` at the first text or loadable media
    outside a hidden subtree.

    ``as_read`` judges what a reader sees (``hides_content``). Without it
    only the ``hidden`` attribute hides: what a save may delete is judged by
    what the markup holds, not by how it is styled.
    """

    def __init__(self, *, as_read: bool) -> None:
        super().__init__(convert_charrefs=True)
        self._as_read = as_read
        self._open: list[bool] = []

    @property
    def _hidden(self) -> bool:
        return any(self._open)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        hidden = (
            _conceals(attributes) if self._as_read else "hidden" in attributes
        )
        if not hidden and not self._hidden:
            source = _SOURCE_ATTRIBUTES.get(tag)
            if tag == "svg" or (
                source and (attributes.get(source) or "").strip()
            ):
                raise _SomethingShows
        if tag not in VOID_ELEMENTS:
            self._open.append(
                hides_content(tag, attributes) if self._as_read else hidden
            )

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_ELEMENTS:
            self._open.pop()

    def handle_endtag(self, tag):
        if tag not in VOID_ELEMENTS and self._open:
            self._open.pop()

    def handle_data(self, data):
        # ``data`` is already decoded (``convert_charrefs``), so a space
        # written ``&#x20;`` or ``&nbsp;`` is whitespace here.
        if not self._hidden and data.strip():
            raise _SomethingShows


def has_visible_content(html: str | None) -> bool:
    """Whether ``html`` shows a reader something: text, or media with a
    source.

    An editor saves an emptied field as ``""``, ``<p></p>`` or
    ``<p>&nbsp;</p>``, so a stored row is no evidence of a document. An
    element the policy keeps but hides (``hides_content``: the ``hidden``
    attribute, a hiding style or class) shows nothing, nor does its content,
    and an image or frame with no source loads nothing. The same rule as the
    storefront's ``hasVisibleContent`` (``shared/utils/translations.ts``) and
    the blog editor's (``static/admin/js/tinymce_blog_slot.js``); change them
    together.
    """
    return _has_content(html, as_read=True)


def _has_content(html: str | None, *, as_read: bool) -> bool:
    if not html:
        return False
    parser = _VisibleContent(as_read=as_read)
    try:
        parser.feed(html)
        parser.close()
    except _SomethingShows:
        return True
    return False


def sanitize_html(html: str) -> str:
    """Return ``html`` reduced to the rich-text policy."""
    if not html:
        return html

    return nh3.clean(
        html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
        attribute_filter=_filter_attribute,
        set_tag_attribute_values=_SET_ATTRIBUTES,
        link_rel=None,
    )


# Attributes whose value is a URL the reader's client loads or follows.
_URL_ATTRIBUTES = frozenset({"href", "src"})


def rewrite_urls(html: str, rewrite: Callable[[str, str], str]) -> str:
    """``html`` under the policy, each link and source it keeps replaced by
    ``rewrite(tag, url)``; a ``#fragment`` is left as written."""
    if not html:
        return html

    def filtered(tag: str, attr: str, value: str) -> str | None:
        kept = _filter_attribute(tag, attr, value)
        if kept is None or attr not in _URL_ATTRIBUTES:
            return kept
        if kept.startswith("#"):
            return kept
        return rewrite(tag, kept)

    return nh3.clean(
        html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
        attribute_filter=filtered,
        set_tag_attribute_values=_SET_ATTRIBUTES,
        link_rel=None,
    )


def resolve_relative_urls(html: str, base_url: str) -> str:
    """``html`` under the policy, its relative links and sources absolute.

    For rich text read away from the site, such as an email, which has no
    address to resolve a path against: ``/blog/12`` becomes
    ``<base_url>/blog/12``. An absolute URL, a ``mailto:``/``tel:`` link
    and a ``#fragment`` are left as written. The stored text is not
    touched; this runs where the copy is sent.
    """
    return rewrite_urls(
        html, lambda tag, url: urljoin(f"{base_url.rstrip('/')}/", url)
    )


_HEADING = re.compile(r"<h([1-6])\b[^>]*>(.*?)</h\1>\s*", re.DOTALL)


def drop_empty_headings(html: str) -> str:
    """Return ``html`` without the headings that show nothing.

    The editor leaves one behind when a heading's text is moved or
    deleted (``<h2 id="..."></h2>``). A reader sees a gap at most, but a
    screen reader announces a blank heading and a search engine reads a
    hole in the page's outline. A heading holding an image stays, and so
    does one whose text a style or class hides: a screen reader reads
    ``sr-only`` text.

    Separate from ``sanitize_html`` because ``lost_content`` refuses what
    that drops, and nothing is lost here.
    """
    return _HEADING.sub(
        lambda heading: (
            heading.group(0)
            if _has_content(heading.group(2), as_read=False)
            else ""
        ),
        html,
    )


class _BuilderSlotSpans(HTMLParser):
    """Inner-HTML character ranges of every outermost builder slot marker."""

    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=False)
        self._line_starts = [0]
        pos = html.find("\n")
        while pos != -1:
            self._line_starts.append(pos + 1)
            pos = html.find("\n", pos + 1)
        self._depth = 0
        self._content_start: int | None = None
        self.spans: list[tuple[int, int]] = []

    def _offset(self) -> int:
        line, col = self.getpos()
        return self._line_starts[line - 1] + col

    def handle_starttag(self, tag, attrs):
        if self._depth > 0:
            if tag == "div":
                self._depth += 1
            return
        if (
            tag == "div"
            and dict(attrs).get(BUILDER_SLOT_ATTR) == BLOG_POST_MIDDLE_SLOT
        ):
            raw = self.get_starttag_text()
            if raw is not None:
                self._content_start = self._offset() + len(raw)
                self._depth = 1

    def handle_endtag(self, tag):
        if self._depth > 0 and tag == "div":
            self._depth -= 1
            if self._depth == 0 and self._content_start is not None:
                end = self._offset()
                if end > self._content_start:
                    self.spans.append((self._content_start, end))
                self._content_start = None


def _builder_slot_spans(html: str) -> list[tuple[int, int]]:
    parser = _BuilderSlotSpans(html)
    parser.feed(html)
    parser.close()
    if parser._depth > 0 and parser._content_start is not None:
        end = len(html)
        if end > parser._content_start:
            parser.spans.append((parser._content_start, end))
    return parser.spans


def empty_builder_slots(html: str) -> str:
    """Return ``html`` with every builder slot marker emptied.

    TinyMCE pads an empty ``<div>`` with ``&nbsp;``, ``<br>`` or empty
    paragraphs, and a write path that skips validation must still never
    store text or markup inside a marker: readers outside the article
    body (meta description, FAQ structured data, table of contents, RSS)
    read the raw HTML.
    """
    if not html or BUILDER_SLOT_ATTR not in html:
        return html
    spans = _builder_slot_spans(html)
    if not spans:
        return html
    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        parts.append(html[cursor:start])
        cursor = end
    parts.append(html[cursor:])
    return "".join(parts)


def _slot_has_content(html: str) -> bool:
    if not html or BUILDER_SLOT_ATTR not in html:
        return False
    return any(
        _has_content(html[start:end], as_read=False)
        for start, end in _builder_slot_spans(html)
    )


class _MarkupCounter(HTMLParser):
    """Counts every element and every ``element[attribute]`` in a fragment."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.counts: Counter[str] = Counter()

    def handle_starttag(self, tag, attrs):
        self.counts[f"<{tag}>"] += 1
        for name, _value in attrs:
            self.counts[f"<{tag} {name}>"] += 1

    handle_startendtag = handle_starttag


def _markup(html: str) -> Counter[str]:
    counter = _MarkupCounter()
    counter.feed(html)
    counter.close()
    return counter.counts


def _removed_markup(html: str, cleaned: str) -> list[str]:
    removed = _markup(html) - _markup(cleaned)
    dropped_elements = {key[1:-1] for key in removed if " " not in key}
    return sorted(
        key
        for key in removed
        if " " not in key or key[1:].split(" ", 1)[0] not in dropped_elements
    )


def removed_markup(html: str) -> list[str]:
    """What ``sanitize_html`` would drop from ``html``, sorted.

    Each entry is an element (``<video>``) or, for an element that is
    kept, one of its attributes (``<iframe src>``). Derived from nh3's
    own output rather than a second reading of the policy, so the two
    cannot disagree. Only removals count: the parser also *adds* markup
    to repair a fragment (an implied ``<tbody>``, a closing tag), and
    that loses nothing. Comments are not reported; they never render.
    """
    if not html:
        return []
    return _removed_markup(html, sanitize_html(html))


# Attributes whose removal loses something a reader gets: where a link
# goes, what an image or player shows. Everything else nh3 drops is
# markup no reader sees - a paste's ``data-*``/``aria-*``/``role``, an
# event handler - and is normalised away without refusing the save.
_CONTENT_ATTRIBUTES = frozenset({"href", "src"})


def lost_content(html: str) -> list[str]:
    """The part of ``removed_markup`` a reader would miss, sorted.

    An element (``<video>``, ``<script>``), a link/media address
    (``<a href>``, ``<iframe src>``), or a builder slot marker holding
    content (``<div data-builder-slot>``: a saved marker is emptied by
    ``RichTextField`` saves, so text or media inside it outside a ``hidden``
    element would be lost, however it is styled). The other
    attributes the policy drops are editor or paste residue: TinyMCE
    keeps every attribute of pasted HTML, so refusing those would block
    a save over something nobody can see.
    """
    if not html:
        return []
    cleaned = sanitize_html(html)
    removed = _removed_markup(html, cleaned)
    lost = [
        key
        for key in removed
        if " " not in key or key[1:-1].split(" ", 1)[1] in _CONTENT_ATTRIBUTES
    ]
    # ``srcset`` alone is not content: an image pasted from a web page
    # carries it beside ``src`` and survives on ``src``. It is only when
    # an image is left with no ``src`` at all that the picture is gone.
    if "<img srcset>" in removed:
        kept = _markup(cleaned)
        if kept["<img>"] > kept["<img src>"]:
            lost.append("<img srcset>")
    if _slot_has_content(cleaned):
        lost.append(f"<div {BUILDER_SLOT_ATTR}>")
    return sorted(set(lost))
