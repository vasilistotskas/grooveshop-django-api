# Rich text

Every admin-authored HTML column is a `core.fields.rich_text.RichTextField`:
product and category descriptions, a product's safety information, blog bodies
and author bios, a blog category's intro and footer text, content pages, a pay
way's description, instructions and confirmation note. One `pre_save` runs on
every write path (the admin, DRF, a shell, a command), in this order:

1. **Refuse lost content and invalid slot markers.** `RichTextField.pre_save`
   runs `self.run_validators(value)`. `validate_rich_text` calls
   `core.utils.sanitize.lost_content`, which names any element, link address,
   media address, or `data-builder-slot` marker holding content (text or
   media outside a `hidden` element, however it is styled) the policy would
   drop; the save raises instead of
   silently stripping it (a non-empty marker raises `slot_marker_content`;
   other lost markup raises `unsupported_markup`, plus `unsupported_embed`
   for unsupported video embeds). `BlogPostTranslation.body` alone also
   carries the placement rules (`src/blog/validators.py`) and the editor
   button (`src/blog/admin/body.py`), refusing a nested marker
   (`slot_marker_nested`), more than one marker (`slot_marker_repeated`), or
   a top-level marker without visible content on both sides
   (`slot_marker_edge`).
2. **Sanitise.** `sanitize_html` reduces the markup to the allowlist in
   `src/core/utils/sanitize.py`. Residue no reader sees (`data-*`, event
   handlers, CSS custom properties such as Dark Reader's
   `--darkreader-inline-color` in a `style`) is dropped without refusing,
   and so is the text's own typography (next section). The allowlist keeps
   `data-builder-slot="blog-post-middle"` on `div` for the inside-the-article
   section marker.
3. **Empty builder slots.** `core.utils.sanitize.empty_builder_slots` (via
   `stored_rich_text`): every `RichTextField` save stores
   `<div data-builder-slot="blog-post-middle"></div>` empty, removing editor
   padding (`&nbsp;`, `<br>`, empty paragraphs, whitespace) and any inner
   content on paths that skip validation. Builder rich text
   (`src/builder/validation.py`) does not run `empty_builder_slots`, so it
   does not empty markers.
4. **Drop empty headings.** `core.utils.sanitize.drop_empty_headings`: the
   editor leaves `<h2 id="..."></h2>` behind when a heading's text is moved.
   A screen reader announces it and it is a hole in the page's outline. Not
   part of `sanitize_html`, so step 1 does not refuse it; a heading holding
   an image stays.
5. **Record image sizes.** `core.utils.rich_text_images.record_natural_sizes`.

The storefront re-sanitises the same markup on render, so it can only ever
show less than what is stored.

Links are stored as the author typed them (the editor's `convert_urls` is
off), so a link to a store page may be a path such as `/blog/post/12`. The
storefront resolves it against its own address; an email has none, so an
email that shows rich text passes it through
`core.utils.sanitize.resolve_relative_urls(html, get_tenant_base_url())`
when it builds its context (a pay way's instructions and confirmation note in
`src/order/emails/customer.py`): relative `href` and `src` values become absolute on
the store's domain, while absolute URLs, `mailto:`/`tel:` links and
`#fragments` stay as written. The stored text is never changed.

## Typography belongs to the theme

A store's typeface and type size are its theme's. Text pasted from Word or a
web page carries its own (`font-family: arial; font-size: 14pt` draws the body
at 18.7 px against a store's 20 px, and a named face is downloaded
mid-render), so the policy drops, from every `style`:

- `font`, `font-family` and `font-size`;
- Word's `mso-*` properties, which no browser reads;
- CSS custom properties (`--name: ...`, browser-extension residue);

and Word's classes (`MsoNormal`, `msocomanchor`) from every `class`. Colour,
alignment, spacing, weight and style stay: they are the author's. A `style`
or `class` left empty goes with its attribute. None of this is lost content,
so a save is never refused for it.

The editor agrees: `TINYMCE_DEFAULT_CONFIG` names no font family or size
control (the Format menu is TinyMCE's default without `fontfamily
fontsize`) and sets `invalid_styles` to `font font-family font-size`, so a
paste already shows what will be stored. `manage.py normalise_rich_text`
(below) brings rows saved earlier in line, storing what a save would
(`stored_rich_text`).

A comment in a `style` is removed with them, and a property name spelled with
a CSS escape is dropped: a browser reads `font-size/**/: 14pt` and
`font-s9ze: 14pt` as a type size.

The page builder's rich-text settings pass `validate_rich_text`,
`sanitize_html` and `record_natural_sizes` when a draft is saved
(`src/builder/validation.py`); builder rich text does not empty slot markers
or run the blog placement rules. Builder documents are not backfilled:
versions and releases are immutable, so a setting saved earlier keeps its
typeface until it is edited.
The storefront therefore keeps its own rule that ignores a typeface and a
size in rendered rich text.

## Image sizes

TinyMCE writes an uploaded image as `<img src=... width="100%" height="100%">`.
Those percentages are the author's layout, not pixels, so the markup does not
say how big the picture is and the storefront cannot ask the media service for
a size that fits the screen or reserve the space.

Step 5 adds the file's real size beside the author's attributes:

```html
<img src="https://static.example/media/shop/uploads/tinymce/a.png"
     width="100%" height="100%"
     data-natural-width="1200" data-natural-height="800">
```

- The names are those of `HTMLImageElement.naturalWidth` / `naturalHeight`.
  `width` / `height` are never touched: replacing `100%` or `75%` with pixels
  would change the page layout.
- Only a file in the saving store's own media directory is measured: the
  `src` path must start with the path of `MEDIA_URL` plus the schema name
  (the host is ignored, because a store's images are served from its own
  static domain). The header is read from storage with Pillow; nothing is
  fetched over the network. EXIF quarter-turn orientations swap the two
  numbers, as a browser shows the file.
- Everything else (another host, a missing or non-image file, an SVG) carries
  no size, and a size left over from an earlier `src` is removed, so the pair
  is always the current file's.
- The attributes are computed on every save. They are on the `img` allowlist
  so a later save keeps them, but a hand-typed value is replaced.

### Backfill

Rows saved before a rule changed are brought up to date with

```bash
uv run python manage.py normalise_rich_text --all-tenants [--dry-run]
```

(`--tenant <schema>` for one store). It discovers the `RichTextField` columns
from the app registry, stores what a save would (the policy, no empty
headings, the image sizes), writes the column directly (no history or
reindex) and is idempotent. A row holding content a save refuses is left as it
is and counted as skipped: edit it in the admin. The search index holds visible text only (next
section), so the sizes cannot change a document. The storefront serves its
cached pages until they expire; run `purge_edge_cache` afterwards to use the
sizes at once.

## Search

A rich-text field is indexed as the words a reader sees, not as HTML:
`core.utils.html_text.visible_text` strips the tags, decodes entities and puts
a space where each tag was. `BlogPostTranslation` (`body`, `body_greeklish*`)
and `ProductTranslation` (`description`, `description_greeklish*`) do this in
`get_additional_meili_fields`, which overrides the raw column, so tag and
attribute text (`src` paths, `style`, `class`) is not searchable. The search
endpoints hydrate hits from the database, so what the storefront shows is the
stored markup.

Documents indexed under another rule keep their old text until reindexed,
per store:

```bash
uv run python manage.py meilisearch_sync_index blog.BlogPostTranslation
uv run python manage.py meilisearch_sync_index product.ProductTranslation
```

(`--tenant`/`--all-tenants` as that command accepts; the index settings do not
change.)

Source: `src/core/fields/rich_text.py`, `src/core/utils/sanitize.py`,
`src/core/utils/rich_text_images.py`, `src/core/utils/html_text.py`,
`src/core/management/commands/normalise_rich_text.py`,
`src/blog/validators.py`, `src/builder/validation.py`.
