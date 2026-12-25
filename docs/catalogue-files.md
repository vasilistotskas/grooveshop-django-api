# Catalogue files

Staff export the store's products to an Excel or a CSV file that can be read
back. The import that reads it is django#1250 and the parts after it; today a
file is only written.

| Where | What |
|---|---|
| `src/product/catalogue/cells.py` | how one value is written in a cell and read back |
| `src/product/catalogue/columns.py` | the one list of columns: key, title, help, kind of cell |
| `src/product/catalogue/rows.py` | the products of an export, 500 at a time |
| `src/product/catalogue/files.py` | the XLSX and the CSV |
| `src/product/catalogue/jobs.py` | the life of a `CatalogueJob`, and its only writer |
| `src/product/admin/catalogue_export.py` | the two actions of the product list |
| `src/product/admin/catalogue_job.py` | the job's page and the download |

## The columns

`COLUMNS` is the list. The export writes it, the import will read it and the
file's own instructions are made of it, so a new column is one entry there. A
key is English and never changes; a text the store writes per language has a
column for each of `settings.LANGUAGES` (`name_el`, `name_en`). Change what a
key means, or how it is written, and `CONTRACT_VERSION` goes up.

- **Codes** (`sku`, `external_reference`, `gtin`, `mpn`) are texts, so `00123`
  keeps its zeros.
- **`price`** is without VAT and before the discount. `price_gross` is the same
  price with VAT. `effective_price`, `prior_price` and `reduction_started_at`
  are in no file ([`product-pricing.md`](product-pricing.md)).
- **`stock_exported`** is the stock when the file was made, so an import can
  tell a stock the merchant changed from one that sales changed.
- **Yes or no** is `1` or `0`: a spreadsheet writes TRUE in its own language.
- **Lists** (`tags`, `images`, `image_alt_*`, `highlights_*`) have `|` between
  the values. A picture or a highlight without a text in a language leaves its
  place empty, so the n-th value is always the n-th picture. The main picture
  is first.
- **`category`** is the whole path, `Home > Kitchen`; **`attributes`** is
  `Colour: Red | Blue; Size: M`. A `>`, `|`, `:`, `;` or `\` that is part of a
  name follows a `\`.
- Categories, attributes and tags go by their name in the **store's** language,
  whoever asks for the file; one without a name there by another language's,
  and one with none at all by `#<id>`.

A value read back is the value written, but for what no spreadsheet keeps: a
line break is `\n` and a character XML cannot hold is gone (`cells.plain`). In
a name or a value of a list, every run of spaces and line breaks is one space.

Two categories with the same name under the same parent have the same path, and
two attributes or tags with the same name look the same: the file cannot tell
them apart.

Not in the file: related products, loyalty points, counters, reviews, wholesale
prices, the manufacturer and the safety information, price-drop alerts. A
soft-deleted product is left out too.

## The two files

**XLSX**: the Products sheet, Instructions and Lists in the language of who
asked, and a hidden `_meta` sheet (contract version, languages, time). Excel
holds 32,767 characters in a cell. openpyxl would cut a longer text, and an
import would then store the cut one, so its cell is left empty; the job counts
such texts and its page says so.

**CSV**: UTF-8 with a byte-order mark, `;` between cells, a decimal comma. With
`,` a Greek spreadsheet puts everything in one column, and `12.5` can turn into
a date. A text goes through `admin.export.csv_cell`, which puts an apostrophe
before a formula. A text that has that apostrophe already gets a second one, so
`read_csv_text` always gives back what was there. A spreadsheet that opens the
CSV and saves it changes it: it drops the zeros a code starts with (checked in
LibreOffice with Greek settings), and Excel also shortens a long number to
`5,20E+12`, turns `10-12` into a date and cuts a text at 32,767 characters. The
XLSX keeps them.

## The job

Both actions of the product list (the selected products, and all the list shows
with its search and filters) make a `CatalogueJob` with the ids of the products
at that moment and open its page, which shows the progress and then the
download.

1. `product.tasks.export_catalogue` claims the row, writes a temporary file
   chunk by chunk and counts each chunk on the row.
2. `jobs._store` moves it to `catalogue/<uuid>.<format>` in the store's private
   folder and marks the job READY, under the row's lock.
3. The staff member who asked gets `team.catalogue_file_ready`: the page's
   link, never the file.

A chunk costs the same queries whatever it holds. What products share is read
once per file, and again only when a chunk has a category, an attribute value or
a tag added since. The row decides at each step whether the work goes on, so a
task delivered twice stores one file, and a job the sweep gave up on is not
finished later, by a retry either.

A worker of the release before the first one with exports does not know the
task and drops its message, so a job made while that release rolls out waits until
the nightly sweep fails it: export again.

`product.tasks.cleanup_catalogue_files` runs every night in every store,
suspended ones too. It deletes the files past `jobs.FILE_TTL` (7 days), keeping
the rows, and fails a job not touched for `jobs.STUCK_AFTER`. A file it cannot
delete, or whose volume is away, keeps its row as it was, for the next night.

## Who

`product.view_product` exports, sees the store's jobs and downloads. A file has
the cost price only when a holder of `product.manage_cost_price` ticks it, and
only a holder can then download it. No address serves a file but
`CatalogueJobAdmin.download_view`.
