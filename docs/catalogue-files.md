# Catalogue files

Staff export the store's products to an Excel or a CSV file, change it in a
spreadsheet and import it again. An import changes products the store has;
creating them, and their categories, brands, attributes, groups, tags and
pictures, is django#1251 and the parts after it.

| Where | What |
|---|---|
| `src/product/catalogue/cells.py` | how one value is written in a cell and read back |
| `src/product/catalogue/columns.py` | the one list of columns: key, title, help, kind of cell |
| `src/product/catalogue/rows.py` | the products of an export, 500 at a time |
| `src/product/catalogue/files.py` | the XLSX and the CSV |
| `src/product/catalogue/jobs.py` | the life of an export |
| `src/product/catalogue/reading.py` | an uploaded file as rows of cells, or why it is refused |
| `src/product/catalogue/checking.py` | what a row would change and what is wrong with it |
| `src/product/catalogue/changes.py` | the one writer of a product's changes |
| `src/product/catalogue/imports.py` | the life of an import |
| `src/product/catalogue/given_back.py` | the files an import gives back: the rows with errors, what was not applied, the values from before |
| `src/product/admin/catalogue_files.py` | the buttons of the product list: the two exports and the upload |
| `src/product/admin/catalogue_job.py` | the export's page and the download |
| `src/product/admin/catalogue_import.py` | the import's page: the preview, Apply, Stop, the downloads |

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

## An import

**Nothing changes before a person has seen what would change.** Uploading a file
only checks it. The page then shows each change as before → after, and Apply is
a button on that page.

1. **Upload** (`imports.request_import`): the file goes to the store's private
   folder. One import is checked or applied at a time in a store, by a unique
   constraint on `CatalogueImport.is_busy`.
2. **Check** (`check_catalogue_import`): reads the file 500 rows at a time and
   writes a `CatalogueImportRow` for each: the product, UPDATE, UNCHANGED or
   ERROR, the changes and the problems. A price is shown without VAT, as it is
   stored, with the price with VAT under it. No product is written. It ends in REVIEW,
   or in FAILED with the reason when the whole file is refused.
3. **Apply** (`imports.start_applying`, from the page): refused while there are
   errors, unless "Skip the rows with errors" is ticked.
4. `apply_catalogue_import` writes 200 rows and queues itself for the next. Each
   row is one short transaction, so a checkout never waits for a file. What is
   done is on the rows: a worker that died, a message delivered twice or a deploy
   in the middle goes on at the first row that is not.
   The products of a chunk whose worker died are indexed for the search by the
   next one: the job's `done` is only counted once a chunk's documents are queued,
   and an advisory lock lets one copy of the task apply an import at a time, as
   another cannot tell what the first still holds.
   `resume_catalogue_imports` (every five minutes) queues again an import that
   did not move for `STALLED_AFTER`, one whose task ran out of time included, and
   ends it after `MAX_RESUMES` times in which no row was gone over.
   A row that fails, whatever the reason, fails alone; a product another
   transaction holds is waited for `LOCK_WAIT_MS`. Only what is not about the row
   (the database, the broker, the task's time limit) stops the chunk.
5. **Stop** ends it after the product it is at: it waits for that row, and each row
   asks first whether the import still goes on. What was applied stays.

The file, its report and its rows go 7 days after the upload, or after Apply; the job
and its counts stay. Nothing can be downloaded from that moment, whenever the nightly
`imports.purge` deletes it. The purge and Apply take the same lock on the import and
read it again under it, so an import applied as its week ends keeps its file.

### What it gives back

No button takes an import back, and importing the original export does not do it: a
`stock` that equals its `stock_exported` and an empty cell change nothing. The rows
hold what each value was, so once an import has ended its page offers, as XLSX files
of the import's own columns:

- **the values from before** (`write_before`): only what the import wrote (`wrote` on
  the row: a value someone had set to the same meanwhile is not in it), with
  `#CLEAR` for what was empty and the stock it set as `stock_exported`, so a sale
  since then is warned of. A file cannot put back a name that was empty, a text longer
  than an Excel cell holds, or a value an import takes for something a spreadsheet did
  (a code `123` that became `00123`, a name `#N/A`): the `problem` column names each.
  The earlier price beside a discount may not come back either, as a wrong price that
  was live for a moment is in the price history it is worked out from
  ([`product-pricing.md`](product-pricing.md)); the page says it beside Apply.
- **what was not applied** (`write_not_applied`): the rows left when it was stopped
  or failed, those that failed, and the columns someone had changed meanwhile.

The check itself writes **the rows with errors** (`write_errors`), as they were
uploaded. None of the three has a row that was applied and needs nothing: importing
that again would set its stock over the sales since. A cell whose value the
spreadsheet lost (a date, a formula without a result) is empty in it.

### The file

XLSX (the Products sheet, else the first one) or CSV. A CSV is read by its
byte-order mark, else as UTF-8, else as cp1253, which is what a Greek Excel
saves; its separator is the one of `;`, `,` and tab that gives the most known
columns in the first row that is not blank. Limits: `CATALOGUE_IMPORT_MAX_BYTES`,
`_MAX_UNPACKED_BYTES`, `_MAX_ROWS`, `_MAX_COLUMNS` (without the `problem` column of the
files an import gives back), and those for the memory of the worker all stores share.

**Memory.** openpyxl reads the package and the cells of a row; `reading._each` hands it
one row at a time and drops everything else in a sheet as it is parsed. openpyxl
itself keeps the height of every row, the links, the merged cells, the conditional
formats, the validations and the shared formulas until the sheet ends. A part with a DTD is
refused, whatever its encoding: it can give each cell attributes the file does not have.
What is parsed in one piece has a limit where it is read, whatever the file calls it:

| What | Limit |
|---|---|
| a part that is not a sheet: the formats, the names of the sheets | `_MAX_PART_BYTES`, 1 MB |
| a row, or one text | `_MAX_ROW_BYTES`, 4 MB, and `_MAX_ROW_MARKS`, 100,000 elements and attributes: a whole row of formatted empty cells has 49,152 |
| the texts of the cells, held while the file is read | `_MAX_STRINGS_BYTES`, 60 MB, and `_MAX_STRINGS`, a million |
| the rows checked and written together | `imports.CHECK_CHUNK`, 500, or `CHECK_LETTERS` |

Over all of it is a ceiling: the check runs in `core.memory.at_most_more`, which lets the
process take `_MAX_MEMORY_BYTES` (400 MB) of address space more and no further. Past it
Python raises `MemoryError`, and the import is refused in words. Without it the kernel
would kill every worker of the pod, and the task would be delivered again. It is a limit on the
worker's own process, which has one task at a time; a child process would have to start
Django again, or be forked beside the threads of the connection pool, for the same limit.

Measured, each file read in a new process: 20,000 products with every text, a height, a
formula and two links in each row, as Excel saves them, add 82 MB. What a sheet has
beside its rows adds nothing. Every limit reached at once, with an emoji in each text,
which makes all its letters take four bytes, adds 292 MB. The most found is 394 MB, two
million attributes with a different name each, as the parser keeps every name it has
seen.

The page names the columns that are not known or not imported
yet, a file that another store exported (from its `_meta`; a CSV has none), and a
file that was applied already within a week. It also says what was taken for
granted: that a file without a Products sheet has more than one, and that a CSV was
read as cp1253, which is what any other old encoding would be read as too.

### What a row means

- The product is found by `sku`, else by `external_reference`. An unknown code, a
  deleted product, two codes of two products and the same product in two rows are
  errors. A SKU is never changed.
- A missing column and an empty cell change nothing. `#CLEAR` empties what may be
  empty.
- **A cell that can mean two things is an error or a warning, never a guess.**
  Errors: a code cut to `5,2E+12` (unless a product has exactly that code; `2E10` is
  always a code, as every spreadsheet writes the `+`), a number turned into a date, a
  formula without a saved result, a `#N/A`, a text of exactly 32,767 characters.
- A code that is what a spreadsheet makes of the product's own when it takes it for a
  number (`123` for `00123`, `20000000000` for `2E10`) is left as it is, with a
  warning. A code that looks like a date (`10-Dec`) gets a warning too, and so does a row that
  goes by `123` when another product has `00123`.
- `12,50` and `12.50` are the same. A price, a stock or another whole number written
  `1.250` as a text is an error: it can be 1250 or 1.25. A size or a weight can have
  three decimals, so there the row says how it was read.
- `price_gross` becomes the price at the row's VAT rate. One still as it was
  exported says nothing, so a file with both columns can be edited in either. Told
  are a `price` that is the product's price with VAT, and a new VAT rate beside the
  old price with VAT.
- A `stock` that equals its `stock_exported` is left alone, whatever was sold
  since. One changed on both sides is set, with a warning.
- The model's own rules hold (`Product.clean`, the fields' validators,
  `validate_rich_text`). A text in a language needs the product's name in it.

### What is written

`changes.save_changes` locks the product and compares again. A column that is no
longer what the preview showed is left as it is and the row says "Changed
meanwhile". The price, its discount and its VAT stand or fall together, also with those
of the three that the row does not change (`beside` on the row): a discount approved
beside a price of 10 does not go on one of 30. It saves
only what changed, with `Product.save` (so the price records of
[`product-pricing.md`](product-pricing.md), the history with "catalogue import
#N" and the alerts are those of an edit by hand; a product that goes back on sale
gets its stock first, as shoppers are told against what they saw last) and `StockManager.set_stock` (one
stock log row). Anything else that changes a product by these columns uses it too.

## Who

`product.view_product` exports, sees the store's jobs and downloads. A file has
the cost price only when a holder of `product.manage_cost_price` ticks it, and
only a holder can then download it. No address serves a file but
`CatalogueJobAdmin.download_view` and an import's `report_view`.

`product.import_catalogue` (ADMIN and OWNER) uploads, sees and applies an import.
The cost prices in a file are read only when a holder of
`product.manage_cost_price` uploads it. Someone else sees that there are some, not
what they are, and can neither download the import's files nor apply it.
