# Rich text

Every HTML column an admin writes is a `core.fields.rich_text.RichTextField`. Read this before you add one,
or change what a save keeps, drops or adds.

The columns are product descriptions and safety information, product category descriptions and footer text,
blog bodies, author bios, a blog category's intro and footer text, content pages, and a pay way's
description, instructions and confirmation note.

| File | What it does |
|---|---|
| `src/core/fields/rich_text.py` | The field, `validate_rich_text`, `stored_rich_text` |
| `src/core/utils/sanitize.py` | The allowlist, `lost_content`, headings, slots, relative links |
| `src/core/utils/rich_text_images.py` | Image sizes |
| `src/core/utils/html_text.py` | The visible text the search index holds |
| `src/core/management/commands/normalise_rich_text.py` | The backfill |
| `src/blog/validators.py`, `src/builder/validation.py` | The blog's and the builder's extra rules |

## What a save does

One `pre_save` runs on every write path (the admin, DRF, a shell, a command), in this order:

1. **Refuses lost content.** `validate_rich_text` calls `lost_content`, which names any element, link
   address, media address or `data-builder-slot` marker holding content that the policy would drop. Content
   is text or media outside a `hidden` element, however it is styled. The save raises instead of stripping:
   `unsupported_markup`, plus `unsupported_embed` for a video other than YouTube or Vimeo, or
   `slot_marker_content` for content inside a marker.
2. **Sanitises.** `sanitize_html` keeps only the allowlist. It drops, without refusing, what no reader sees
   (`data-*`, event handlers, CSS custom properties in a `style`) and the text's own typography (below).
   The allowlist keeps `data-builder-slot="blog-post-middle"` on `div`, the marker for the
   inside-the-article section.
3. **Empties builder slots.** `empty_builder_slots` stores the marker empty, removing editor padding
   (`&nbsp;`, `<br>`, empty paragraphs, whitespace) and any content on paths that skip validation.
4. **Drops empty headings.** The editor leaves `<h2 id="..."></h2>` behind when a heading's text is moved,
   and a screen reader announces it. A heading holding an image stays. This is not part of `sanitize_html`,
   so step 1 does not refuse it.
5. **Records image sizes** (`record_natural_sizes`, below).

The storefront sanitises the same markup again when it renders, so it can only show less than what is
stored.

### The blog body's marker rules

`BlogPostTranslation.body` adds placement rules (`src/blog/validators.py`) and an editor button
(`src/blog/admin/body.py`). A save refuses:

| Code | Refused because |
|---|---|
| `slot_marker_nested` | The marker is inside another element |
| `slot_marker_repeated` | There is more than one marker |
| `slot_marker_edge` | A top-level marker has no visible content on one side |

### Builder rich text

The page builder's rich-text settings run `validate_rich_text`, `sanitize_html` and `record_natural_sizes`
when a draft is saved (`src/builder/validation.py`). They do not empty slot markers or run the blog's rules.
Builder documents are not backfilled, because versions and releases are immutable.

## Typography belongs to the theme

A store's typeface and type size are its theme's. Text pasted from Word or a web page carries its own, so
the policy drops:

- `font`, `font-family` and `font-size` from every `style`;
- Word's `mso-*` properties, which no browser reads;
- CSS custom properties (`--name: ...`), which browser extensions leave;
- a comment in a `style`, and a property name spelled with a CSS escape, because a browser reads
  `font-size/**/: 14pt` and `font-s\69ze: 14pt` as a type size;
- Word's classes (`MsoNormal`, `msocomanchor`) from every `class`.

Colour, alignment, spacing, weight and style stay: they are the author's. A `style` or `class` left empty
goes with its attribute. None of this is lost content, so a save is never refused for it.

The editor agrees, so a paste already shows what will be stored. `TINYMCE_DEFAULT_CONFIG` offers no font
family or size control and sets `invalid_styles` to `font font-family font-size`. The storefront also
ignores a typeface and a size in rendered rich text, for builder documents saved with one.

## Links

Links are stored as typed (the editor's `convert_urls` is off), so a link to a store page may be a path such
as `/blog/post/12`. The storefront resolves it against its own address. An email has none, so pass rich
text through `resolve_relative_urls(html, get_tenant_base_url())` when you build an email's context (a pay
way's instructions and confirmation note in `src/order/emails/customer.py`). Relative `href` and `src`
become absolute on the store's domain; absolute URLs, `mailto:`, `tel:` and `#fragment` links stay. The
stored text does not change.

## Image sizes

TinyMCE writes an uploaded image as `<img src=... width="100%" height="100%">`. Those percentages are the
author's layout, so the storefront cannot ask the media service for a size that fits the screen, or reserve
the space. A save adds the file's real size beside them:

```html
<img src="https://static.example/media/shop/uploads/tinymce/a.png"
     width="100%" height="100%"
     data-natural-width="1200" data-natural-height="800">
```

- The names follow `HTMLImageElement.naturalWidth` and `naturalHeight`. `width` and `height` are never
  touched, because pixels in place of `100%` would change the layout.
- Only a file in the saving store's own media directory is measured: the `src` path starts with the path of
  `MEDIA_URL` plus the schema name. The host is ignored, because a store's images are served from its own
  static domain.
- The header is read from storage with Pillow, and nothing is fetched over the network. EXIF quarter turns
  swap the two numbers, as a browser shows the file.
- Another host, a missing or non-image file, or an SVG gets no size, and a size left from an earlier `src`
  is removed.
- The sizes are computed on every save, so a hand-typed value is replaced.

## Backfill after a rule changes

```bash
uv run python manage.py normalise_rich_text --all-tenants [--dry-run]
```

`--tenant <schema>` takes one store. The command finds the `RichTextField` columns in the app registry and
stores what a save would. It writes the column directly, with no history and no reindex, and is safe to
run again.

- A row holding content that a save refuses is left as it is and counted as skipped. Edit it in the admin.
- The storefront serves cached pages until they expire, so run `purge_edge_cache` to serve the change at
  once.

## Search

A rich-text field is indexed as the words a reader sees: `visible_text` strips the tags, decodes entities and
puts a space where each tag was. The blog body, the product description and the content page body do this
in `get_additional_meili_fields`, so attribute text (`src` paths, `style`, `class`) is not searchable. The
search endpoints read hits from the database, so the storefront shows the stored markup.

Documents indexed under another rule keep their old text until they are reindexed, per store:

```bash
uv run python manage.py meilisearch_sync_index blog.BlogPostTranslation
uv run python manage.py meilisearch_sync_index product.ProductTranslation
uv run python manage.py meilisearch_sync_index page_config.ContentPageTranslation
```

The command takes `--tenant` or `--all-tenants`.
