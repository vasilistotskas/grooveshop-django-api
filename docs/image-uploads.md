# Image uploads

Which images the platform accepts, what it changes in them, and how their names and sizes are stored. Read
this before you add an upload path, a size limit or an image size field.

The media service (`grooveshop-media-stream`) serves every uploaded image. It refuses a source above its
per-format byte cap and shows a placeholder instead. So the API refuses at upload what the media service
would refuse when the image is shown.

## The limits are the media service's

`src/core/data/image-limits.json` is a pinned copy of `contract/image-limits.json` in
`grooveshop-media-stream` (per-format byte caps and a pixel limit; `grooveshop-media-stream/docs/image-limits.md` says what
is refused). Nothing reads the media service at runtime, and nobody writes the limits a second time.

- `.github/scripts/sync_upstream_sources.py` writes the copy.
- `tests/fixtures/upstream-sources.lock.json` pins it by git id, and
  `tests/unit/core/test_upstream_sources_pin.py` fails on a hand edit.
- The weekly `upstream-sources.yml` workflow fails when the media service has changed the file.

To refresh it, run the script, run `tests/unit/core/test_uploads.py` and the builder media tests, and
commit.

## The rule

Every upload path calls `core.uploads.prepare_servable_image`. It first makes the upload fit, then judges
the result with `validate_servable_image`, so nothing the rule refuses gets through.

| Check | Refusal code |
|---|---|
| The format is read from the content (Pillow), never from the name or declared type | |
| A raster the media service does not serve, such as BMP or ICO | `unsupported_image_type` |
| At most the format's byte cap | `file_too_large` |
| At most `UPLOAD_IMAGE_MAX_PIXELS` (default 40 megapixels, never above the media service's limit) | `image_too_large` |
| A JPEG has at most `MAX_JPEG_SCANS` (100) scans | `too_many_scans` |
| Anything else, including a file that opens and cannot be decoded | `invalid_image` |

- **The scan limit** is counted in the file before anything decodes it. A small file with very many scans
  keeps a decoder busy for minutes, the media service's too. A progressive photo has about ten.
- **SVG** is accepted where a path allows it, checked against the SVG cap before it is parsed. It is refused
  for script, `foreignObject`, event handlers and `javascript:` or scriptable `data:` URLs.

## A big photo is shrunk, not refused

A raster over its byte cap or the pixel budget is re-encoded in the **same format**
(`src/core/image_normalise.py`):

1. The EXIF orientation is applied.
2. It is scaled down to `UPLOAD_IMAGE_MAX_EDGE` on its long side (default 4096), at `UPLOAD_IMAGE_QUALITY`
   for lossy formats.
3. It is scaled down further by a quarter at a time until it fits its cap.

The colour profile is kept, nothing is enlarged, and an upload within its caps is returned untouched. It is
refused with `file_too_large` only when no step fits.

**GPS is removed from every raster upload**, shrunk or not. An EXIF GPS block or an XMP packet naming GPS
fields makes the file be re-encoded at its own size, keeping the rest of the EXIF.

An animated GIF or WebP cannot be resized or stripped without flattening it, so one that needs either is
refused (`animated_image_not_normalisable`). SVG is never re-encoded.

Only a **new** upload is prepared. A stored file is never rewritten, so a row with an old image can still be
edited around it.

## Where it applies

| Path | How |
|---|---|
| Admin forms and TinyMCE upload (`core.views.upload_image`) | `core.forms.image.ImageAndSvgField.to_python` returns the shrunk file |
| DRF `ModelSerializer` fields of an `ImageAndSvgField` | `CoreConfig.ready` maps them to `ServableImageField` |
| Product images through the API | `ServableImageField(formats=PRODUCT_IMAGE_FORMATS)`: no GIF or TIFF |
| Pictures of a product import (`src/product/catalogue/fetching.py`) | `prepare_servable_image`, product formats, no SVG. The download stops at the largest cap |
| A social provider's avatar (`src/user/tasks.py`) | `prepare_servable_image`, no SVG. A refused picture is dropped |
| The page builder's media library (`src/builder/media_services.py`) | `prepare_servable_image`, no SVG |

The models with an `ImageAndSvgField` include products, categories, blog posts and categories, accounts,
shipping providers, pay ways, loyalty tiers and countries.

`FILE_UPLOAD_MAX_MEMORY_SIZE` is not a size limit: it is Django's threshold for holding an upload in memory
or spooling it to disk. No rule reads it.

## The stored name

`core.utils.files.unique_upload_name` names every new public upload
`<readable part>-<32 random hex digits><extension>`. A name freed by a deletion is therefore never given to
another file, whose address would show the old image from every cache that holds it.

- Model fields use it through `upload_to=UniqueUploadTo("uploads/<folder>")`, the builder's media library
  through `asset_upload_path`, and the editor through `core.views.upload_image`.
- A long name loses the end of its readable part, never the random one, to fit 100 characters with the
  folder.
- Files stored earlier keep their names.
- A profile photo's name holds no word of the upload's (`user_photo_upload_to`,
  [GDPR erasure](gdpr-erasure.md)).
- The field decides, not the storage, because some names must stay: the demo store finds its images by
  theirs (`src/devtools/demo_media.py`).

## Finding stored images the media service refuses

```bash
uv run python manage.py report_unservable_media [--schema <schema>]
```

It lists the files in `MEDIA_ROOT` that are over a cap or the pixel limit, or not an image. It only reads:
what to do with a store's file is the owner's call. A file that no row uses any more is a different matter:
see [unreferenced files](unreferenced-files.md).

## The displayed size is stored

The storefront states an image's size (`og:image:width` and `height`, and schema.org `ImageObject`) from
the upload, without fetching it. So every image that feeds one stores the size a browser shows: EXIF
orientation applied, as the media service does before resizing. An SVG has no size and stores `null`.

| Model | Columns | API, beside `mainImagePath` |
|---|---|---|
| `blog.BlogPost`, `blog.BlogCategory` | `image_width`, `image_height` | `mainImageWidth`, `mainImageHeight` on the post and category serializers |
| `user.UserAccount` (a blog author's avatar) | same | on `UserPublicSerializer` |
| `product.ProductImage` | same | on `ProductImageSerializer`. A product's card, detail and search hit carry its main image's |

A search hit reads the size from the database, not the index (`Product.main_image`, prefetched).

| File | What it does |
|---|---|
| `src/core/utils/image_size.py` | `displayed_size` and `displayed_dimensions`, the one measurement |
| `src/core/fields/image.py` | `ImageAndSvgField` with `width_field` and `height_field` |
| `src/core/api/image_field.py` | `MainImageSizeMixin` |
| `src/core/management/commands/backfill_image_dimensions.py` | measures rows without a size |

### When it measures

- When a different file is assigned (an upload, another stored file or `FieldFile.save`), and on the save
  that adds a row built with a file.
- Never on a later save of the same file, even one that has no size, and never when a row is loaded. Django's
  own `ImageField` would open the file of every loaded row with a null size, which an SVG row always has.
- A queryset `update()` bypasses the field, so write the size yourself (as `devtools.demo_blog` does).
- A file Pillow cannot read (corrupt, or cut inside its header) keeps `null`, and the save still succeeds.
- A PNG's EXIF orientation counts only when its `eXIf` chunk comes before the pixel data: libvips ignores one
  after it. So a PNG is measured without decoding its pixels.

### Measuring older rows

```bash
uv run python manage.py backfill_image_dimensions --all-tenants [--dry-run]
```

- It reads only each file's header and writes the two columns directly: no save, history or reindex.
- It then queues the purge of the cache surfaces that render a changed model, as a save would.
- It covers suspended stores, reports SVGs and missing files, and is safe to run again.
