# Catalogue files

Staff export the store's products to an Excel or a CSV file, change it in a
spreadsheet and import it again. An import changes products the store has and
creates new ones, with their categories, brands, attributes, variant groups and
tags. Pictures are not imported yet (django#1252).

| Where | What |
|---|---|
| `src/product/catalogue/cells.py` | how one value is written in a cell and read back |
| `src/product/catalogue/columns.py` | the one list of columns: key, title, help, kind of cell |
| `src/product/catalogue/names.py` | what a file calls a category, brand, attribute, value or tag, and which one a name means |
| `src/product/catalogue/rows.py` | the products of an export, 500 at a time |
| `src/product/catalogue/files.py` | the XLSX and the CSV |
| `src/product/catalogue/jobs.py` | the life of an export |
| `src/product/catalogue/reading.py` | an uploaded file as rows of cells, or why it is refused |
| `src/product/catalogue/checking.py` | what a row would do and what is wrong with it (`checked.py` is the row once checked) |
| `src/product/catalogue/related.py` | the same for the columns that name other rows of the store |
| `src/product/catalogue/groups.py` | the variant groups, which only all the rows together show |
| `src/product/catalogue/relations.py` | reading and writing those columns on a product |
| `src/product/catalogue/changes.py` | the one writer of a new product and of a product's changes |
| `src/product/catalogue/making.py` | making the names an import needs, before its rows |
| `src/product/catalogue/imports.py` | the life of an import |
| `src/product/admin/catalogue_files.py` | the buttons of the product list: the two exports and the upload |
| `src/product/admin/catalogue_job.py` | the export's page and the download |
| `src/product/admin/catalogue_import.py` | the import's page: the preview, Apply, Stop, the report |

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
  whoever asks for the file; one without a name there by another language's.
- **`#12`** is the row with that id. The export writes it for a variant group,
  for one without any name, and wherever the name alone does not pick out the
  row: two categories of one path, two tags or attributes of one name
  (`Names.written`). A name that itself looks like `#12` is written `\#12`.

A value read back is the value written, but for what no spreadsheet keeps: a
line break is `\n` and a character XML cannot hold is gone (`cells.plain`). In
a name or a value of a list, every run of spaces and line breaks is one space.

Not in the file: related products, loyalty points, counters, reviews, wholesale
prices, the manufacturer and the safety information, price-drop alerts. A
soft-deleted product is left out too.

## The two files

**XLSX**: the Products sheet, Instructions and Lists in the language of who
asked, and a hidden `_meta` sheet (contract version, languages, store, time). Excel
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

## An export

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

A chunk costs the same queries whatever it holds; what products share is read
once per file. The row decides at each step whether the work goes on, so a task
delivered twice stores one file, and a job the sweep gave up on is not finished
later.

A worker of the release before the first one with exports does not know the
task and drops its message, so a job made while that release rolls out waits until
the nightly sweep fails it: export again.

`product.tasks.cleanup_catalogue_files` runs every night in every store,
suspended ones too. It deletes the files past `jobs.FILE_TTL` (7 days), keeping
the rows, and fails a job not touched for `jobs.STUCK_AFTER`. A file it cannot
delete keeps its row as it was, for the next night.

## An import

**Nothing changes before a person has seen what would change.** Uploading a file
only checks it. The page then shows each new product, each change as before →
after and each name the import would create, and Apply is a button on that page.

1. **Upload** (`imports.request_import`): the file goes to the store's private
   folder. One import is checked or applied at a time in a store, by a unique
   constraint on `CatalogueImport.is_busy`.
2. **Check** (`check_catalogue_import`): reads the file 500 rows at a time and
   writes a `CatalogueImportRow` for each: the product, CREATE, UPDATE,
   UNCHANGED or ERROR, the changes and the problems. What only the whole file
   shows (a code twice, the variant groups) is settled after the last row, and
   the names to create become `CatalogueImportName` rows. Nothing else is
   written. It ends in REVIEW, or in FAILED with the reason when the whole file is
   refused.
3. **Apply** (`imports.start_applying`, from the page): refused while there are
   errors, unless "Skip the rows with errors" is ticked.
4. `apply_catalogue_import` first makes the names (`making.make_names`), then
   writes 200 rows, and queues itself for the next. Each name and each row is one
   short transaction, so a checkout never waits for a file. What is done is on
   them: a worker that died, a message delivered twice or a deploy in the middle
   goes on at the first that is not.
   `resume_catalogue_imports` (every five minutes) queues again an import that
   did not move for `STALLED_AFTER`, and ends it after `MAX_RESUMES` times.
5. **Stop** ends it between two chunks. What was applied stays.

The file, its report and its rows go after 7 days (`imports.purge`); the job, its
counts and the names it made stay.

While the first release with new products rolls out, a worker of the release
before it can take an import that the new one checked. It does not know new
products or the columns that name other rows, so it leaves them out or fails the
import: upload the file again once the rollout has ended.

### The file

XLSX (the Products sheet, else the first one) or CSV. A CSV is read by its
byte-order mark, else as UTF-8, else as cp1253, which is what a Greek Excel
saves; its separator is the one of `;`, `,` and tab that gives the most known
columns. Limits: `CATALOGUE_IMPORT_MAX_BYTES`, `_MAX_UNPACKED_BYTES`, `_MAX_ROWS`,
`_MAX_COLUMNS`. The page names the columns that are not known or not imported
yet, a file that another store exported (from its `_meta`; a CSV has none), and a
file that was applied already within a week.

### What a row means

- The product is found by `sku`, else by `external_reference`. A deleted product,
  two codes of two products and the same product in two rows are errors. A SKU is
  never changed.
- **An unknown code is a new product.** It needs a name in the store's language, a
  price (`price` or `price_gross`) and a VAT rate the store has. A code of digits
  that a product has with more or fewer zeros before it is an error, never a second
  product. The same new code in two rows is an error of both.
- A new product and a new category are hidden, unless "Show new products in the
  store" was ticked at the upload; `active` = 0 hides a product all the same. The
  address is made from the name when `slug` is empty.
- A missing column and an empty cell change nothing. `#CLEAR` empties what may be
  empty.
- What a spreadsheet does to a cell is an error and never a guess: a code cut to
  `5,2E+12`, a number turned into a date, a formula without a saved result, a
  `#N/A`, a text of exactly 32,767 characters. A code that only lost the zeros at
  its start is left as it is, with a warning.
- `12,50` and `12.50` are the same. A price written `1.250` is an error: it can be
  1250 or 1.25.
- `price_gross` becomes the price at the row's VAT rate. One still as it was
  exported says nothing, so a file with both columns can be edited in either.
- A `stock` that equals its `stock_exported` is left alone, whatever was sold
  since. One changed on both sides is set, with a warning.
- The model's own rules hold (`Product.clean`, the fields' validators,
  `validate_rich_text`). A text in a language needs the product's name in it. A
  text is compared as a save would store it (`Field.saved`), so a page whose HTML
  a save cleans changes once and not at every import.

### Names of other rows

- A name is looked for in the store's language, then in the others. A brand is
  found in any letter case.
- **A name that several rows have is an error that gives their numbers**; the
  number in place of the name (`#12`) picks one. So is a number the store does not
  have, and any number in a file that another store exported (from its `_meta`),
  except in `variant_group`, where it then only ties rows.
- A name that differs from one of the store only in accents or letter case is never
  matched: it is a new name, shown with the one it is close to.
- **What may be created** is chosen at the upload: brands, tags and attribute values
  (on), categories and attributes (off). What may not is an error of its row. The
  page lists each new name once with the number of rows that use it; a row with an
  error does not count, and a name only such rows use is not made.
- `tags` is the whole set. `attributes` gives each attribute it names exactly its
  values (`Colour:` takes them all away) and leaves the others.
- `highlights_<language>`: the n-th is the n-th of every language, and a place that is
  empty in all of them is none. When someone edited one language since the check,
  all are left alone.
- **`variant_group`**: `#12` is a group of the store. Any other text ties the rows that
  have it: to the group their products share already, else to a new one. Products of
  two groups under one text are an error of all its rows.
- `variant_group_name_<language>` is the group's title, changed once for the group. A
  row that has the title as it was exported says nothing; two new titles for one
  group are an error.
- A new attribute becomes a variant choice (`is_variant`) only when products of one
  group in the file have different values of it.

### What is written

`changes.save_changes` locks the product and compares again. A column that is no
longer what the preview showed is left as it is and the row says "Changed
meanwhile"; the price, its discount and its VAT stand or fall together. It saves
only what changed, with `Product.save` (so the price records of
[`product-pricing.md`](product-pricing.md), the history with "catalogue import
#N" and the alerts are those of an edit by hand) and `StockManager.set_stock` (one
stock log row). A new category also brings the price records in line
(`sync_product_prices`), since a promotion can cover it. Anything else that changes a
product by these columns uses it too.

`changes.create_product` makes a new product the same way: hidden unless `active` says
otherwise, its stock through `set_stock`. A row that fails leaves no product.

`making.make_names` looks again for each name before it makes it, holding its
`CatalogueImportName` locked: one that staff made after the check is used, one that is
ambiguous by now is left, and the rows that need it fail and say why.

## Who

`product.view_product` exports, sees the store's jobs and downloads. A file has
the cost price only when a holder of `product.manage_cost_price` ticks it, and
only a holder can then download it. No address serves a file but
`CatalogueJobAdmin.download_view` and an import's `report_view`.

`product.import_catalogue` (ADMIN and OWNER) uploads, sees and applies an import.
The cost prices in a file are read only when a holder of
`product.manage_cost_price` uploads it. Someone else sees that there are some, not
what they are, and can neither download the report nor apply the import.
