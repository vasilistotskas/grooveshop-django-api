# Catalogue files

Staff export the store's products to an Excel or a CSV file, change it in a
spreadsheet and import it again. An import changes products the store has and
creates new ones, with their categories, brands, attributes, variant groups,
tags and pictures. It also reads the export of a WooCommerce shop as it is.

| Where | What |
|---|---|
| `src/product/catalogue/cells.py` | how one value is written in a cell and read back |
| `src/product/catalogue/columns.py` | the one list of columns: key, title, help, kind of cell |
| `src/product/catalogue/names.py` | what a file calls a category, brand, attribute, value or tag, and which one a name means |
| `src/product/catalogue/rows.py` | the products of an export, 500 at a time |
| `src/product/catalogue/files.py` | the XLSX and the CSV |
| `src/product/catalogue/jobs.py` | the life of an export |
| `src/product/catalogue/reading.py` | an uploaded file as rows of cells, or why it is refused |
| `src/product/catalogue/sources.py` | the file as rows of our columns, whoever wrote it |
| `src/product/catalogue/woocommerce/` | WooCommerce's export: its headings, its cells, what the whole file shows, its rows as ours |
| `src/product/catalogue/checking.py` | what a row would do and what is wrong with it (`checked.py` is the row once checked) |
| `src/product/catalogue/related.py` | the same for the columns that name other rows of the store |
| `src/product/catalogue/notices.py` | what there is to say of an uploaded file as a whole |
| `src/product/catalogue/settling.py` | what only the whole file shows: a code twice, the names to create |
| `src/product/catalogue/groups.py` | the variant groups, which only all the rows together show |
| `src/product/catalogue/relations.py` | reading and writing those columns on a product |
| `src/product/catalogue/changes.py` | the one writer of a new product and of a product's changes |
| `src/product/catalogue/making.py` | making the names an import needs, before its rows |
| `src/product/catalogue/locks.py` | what each name and each row does first: whether the import goes on, and how long to wait |
| `src/product/catalogue/imports.py` | the life of an import |
| `src/product/catalogue/pictures.py` | what a row says of a product's pictures, and what is wrong with it |
| `src/product/catalogue/fetching.py` | fetching the pictures, after the rows |
| `src/product/catalogue/purging.py` | what goes when an import's week is over |
| `src/product/catalogue/pauses.py` | the sites that are left alone for a while |
| `src/product/catalogue/arranging.py` | the pictures of a product in their places, beside what someone did since the check |
| `src/product/catalogue/given_back.py` | the files an import gives back: the rows with errors, what was not applied, the values from before |
| `src/product/catalogue/undoing.py` | the undo of an import: what a row gives back, removes or leaves |
| `src/product/catalogue/undoing_names.py` | the names and the titles of groups that an undo takes back |
| `src/product/catalogue/undoing_pictures.py` | the pictures as an undo leaves them |
| `src/product/catalogue/uses.py` | what in the store uses a row, from every relation that points at it |
| `src/product/admin/catalogue_files.py` | the buttons of the product list: the two exports and the upload |
| `src/product/admin/catalogue_job.py` | the export's page and the download |
| `src/product/admin/catalogue_questions.py` | the form that asks what another shop's file does not say |
| `src/product/admin/catalogue_import.py` | the page of an import and of its undo: the preview, Apply, Stop, Undo, the downloads |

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
only checks it. The page then shows each new product, each change as before →
after and each name the import would create, and Apply is a button on that page.

1. **Upload** (`imports.request_import`): the file goes to the store's private
   folder. One import is checked or applied at a time in a store, by a unique
   constraint on `CatalogueImport.is_busy`.
2. **Check** (`check_catalogue_import`): reads the file 500 rows at a time and
   writes a `CatalogueImportRow` for each: the product, CREATE, UPDATE,
   UNCHANGED or ERROR, the changes and the problems. A price is shown without VAT,
   as it is stored, with the price with VAT under it. What only the whole file
   shows (a code twice, the variant groups) is settled after the last row, and
   the names to create become `CatalogueImportName` rows. Nothing else is
   written. It ends in REVIEW, or in FAILED with the reason when the whole file is
   refused. One file is checked at a time over all stores (see Memory): the next stays
   PENDING, its page says that it waits for its turn, and its task ends and comes back
   after `TURN_AGAIN_AFTER`, so that no worker process stands waiting.
3. **Apply** (`imports.start_applying`, from the page): refused while there are
   errors, unless "Skip the rows with errors" is ticked.
4. `apply_catalogue_import` first makes the names (`making.make_names`), then
   writes 200 rows, and queues itself for the next. Each name and each row is one
   short transaction, so a checkout never waits for a file. What is done is on
   them: a worker that died, a message delivered twice or a deploy in the middle
   goes on at the first that is not.
   The products of a chunk whose worker died are indexed for the search by the
   next one: the job's `done` is only counted once a chunk's documents are queued,
   and an advisory lock lets one copy of the task apply an import at a time, as
   another cannot tell what the first still holds.
   `resume_catalogue_imports` (every five minutes) queues again an import that
   did not move for `STALLED_AFTER`, one whose task ran out of time included, and
   ends it after `MAX_RESUMES` times in which no chunk of names was made and no row gone over.
   A name or a row that fails, whatever the reason, fails alone, and the rows that
   need the name say so; what another transaction holds is waited for
   `locks.LOCK_WAIT_MS`. Only what is not about the one name or row
   (the database, the broker, the task's time limit) stops the chunk.
   After the last row come the pictures (see Pictures).
5. **Stop** ends it after the product it is at: it waits for that row, and each name
   and each row asks first whether the import still goes on. What was applied stays.

The file, its report and its rows go 7 days after the upload, or after Apply; the job,
its counts and the names it made stay. Nothing can be downloaded from that moment,
whenever the nightly `purging.purge` deletes it. The purge and Apply take the same lock
on the import and read it again under it, so an import applied as its week ends keeps
its file.

While the first release with new products rolls out, a worker of the release
before it can take an import that the new one checked. It does not know new
products or the columns that name other rows, so it leaves them out or fails the
import: upload the file again once the rollout has ended.

### What it gives back

Importing the original export does not take an import back: a `stock` that equals its
`stock_exported` and an empty cell change nothing. "Undo" does (below). The rows hold
what each value was, so once an import has ended its page also offers, as XLSX files of
the import's own columns, for who wants back only some of it:

- **the values from before** (`write_before`): only what the import wrote (`wrote` on
  the row: a value someone had set to the same meanwhile is not in it), with
  `#CLEAR` for what was empty and the stock it set as `stock_exported`, so a sale
  since then is warned of. Categories, brands, tags
  and attributes go by their numbers in it, as one can have another name by then. The
  products, the names and the group titles the import made stay. A file cannot put back a name that was empty, a text longer
  than an Excel cell holds, or a value an import takes for something a spreadsheet did
  (a code `123` that became `00123`, a name `#N/A`): the `problem` column names each.
  The earlier price beside a discount may not come back either, as a wrong price that
  was live for a moment is in the price history it is worked out from
  ([`product-pricing.md`](product-pricing.md)); the page says it beside Apply.
- **what was not applied** (`write_not_applied`): the rows left when it was stopped
  or failed, those that failed, and the columns someone had changed meanwhile. A row
  tied to a group the import made names it by its number, so that the rest joins it.
  A group's new title that was not given is on each of its rows here; one whose rows
  change nothing else is not in the file.

The check itself writes **the rows with errors** (`write_errors`), as they were
uploaded. None of the three has a row that was applied and needs nothing: importing
that again would set its stock over the sales since. A cell whose value the
spreadsheet lost (a date, a formula without a result) is empty in it.

### Undo

"See what an undo would change", on the page of an import that ended, makes a job of
kind UNDO: a `CatalogueImport` whose `undoes` is the import and whose rows come from the
import's rows instead of a file (`undoing.plan`). Everything else is the import's: one at
a time in a store, the preview before anything changes, Apply and Stop, one transaction
for each row and each name, the resume after a worker that died, the 7 days. It reads no
file, so it takes no turn with the checks.

It can be asked for while the import's own rows are there, also when the import was
stopped or failed half way, and once: not after an undo that finished, and an undo has
none. After one that was stopped, or that finished with rows or names that failed
(something else held them), a new one does what is left. While an undo is at work
the purge leaves the rows of its import.

The preview and Apply ask the same functions, Apply with the row locked, so what someone
did in between counts; and Apply touches only the columns that the preview showed.

| What the import did | What the undo does |
|---|---|
| changed a column | gives the value back while the product still has what the import wrote; else leaves it and says so. The price, its discount and its VAT stand or fall together, and so do the highlights of every language |
| changed the stock | takes away what the import added (`quantity_delta` of its stock log row), so sales since stay counted; never below 0. A stock that someone set since (a stock log row with a reason code: an edit by hand, another import, an AI app) stays, unless what set it was an import that was itself undone |
| gave a name in a language the product did not have | deletes the translation, unless other texts are in it by now |
| made a product | removes it for good when nothing points at it and nobody saved it or moved its stock since; else hides it. One that a page shows stays as it is |
| made a brand, tag, category, attribute, value or group | removes it, after the rows, when nothing uses it any more and nobody edited it; else leaves it and says why |
| gave a group of the store a new title | gives the old one back while it still has the new one |
| added a picture | removes it, unless someone changed its text since |
| replaced a picture | brings it back, with its texts and its place, while its file is there: the row names it (`pictures_before`), so the sweep of unused files leaves it |
| changed the text of a picture, or which is the main one | gives the old one back while it still has the new one, or the main one is still the one the import set |

- **Removed, not soft-deleted.** A soft-deleted product keeps its code, so the corrected
  file would be refused for its own products. Its history keeps a last row.
- **Rows are known by their numbers.** An import keeps the number of what it gave a product
  (`wrote_by_number`) and what a name it made was like (`made_as`), so a brand renamed
  since is still the brand it gave, and a category moved since is one that someone changed.
  An import applied before the release that keeps them has neither: what it cannot tell,
  its undo leaves as it is and lists.
- **"Uses" is every relation that points at the row** (`uses.used`), but for its own
  parts, which `uses._OWN` lists. A model that gets a foreign key to a product later is a
  use until someone lists it there, so the undo hides rather than removes.
- **What the pages show is no relation**, so `builder.uses.DocumentUses` is asked too, for
  products and categories: the current release (`BuilderReference`), what is scheduled,
  and the drafts, which are read by the storefront's catalogue. A block the catalogue does
  not explain counts as naming every number in it. Hidden or removed, a product leaves its
  page with an empty block that cannot be published again, so it stays and the row names
  the pages; so does one that the import turned on and the undo would turn off. Apply asks
  while it holds the documents (`builder.uses.hold_documents`): nothing is saved or
  published between the answer and the removal. While the storefront does not answer, the preview is refused and Apply waits
  for the next try. Drafts are asked about only when the store has any.
- **Nobody hears of it.** Rows are saved under `product.news.untold`: a price or a stock
  that goes back sends no price-drop or back-in-stock message.
- **Prices go through `Product.save`** as from now on. The days of the import's price stay
  in the price records, and the 30-day price counts them
  ([`product-pricing.md`](product-pricing.md)).
- The history says "undo of catalogue import #N" and the stock log has the reason
  `catalogue_undo`.
- An import with cost prices is undone by a holder of `product.manage_cost_price`.

While the first release with it rolls out, a worker of the release before can take an
undo. It does not know one: it leaves the preview to the next resume, or applies only a part.
Ask for an undo once the rollout has ended.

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

The limit is one process's, and a pod runs four beside each other, so **one file is
checked at a time, whichever store's it is**: `_check` runs while its session holds the
advisory lock `imports.CHECK_TURN`, whose name has no store in it. The lock ends with the
session, so a worker that dies leaves it free, and the task's soft time limit is the
longest a check can hold it: it ends the check for good, also in the middle of a
statement (`core.db.locks` then ends the session). Who waits is served in no order: the
first to ask once it is
free. A waiting import counts as moving, so `resume_catalogue_imports` never gives up on
it. Apply does not take a turn: it reads no file, and only a store with very many names
comes near the ceiling. A queue with a worker of its own would hold its memory all day,
and would still need the lock during a rollout, when two of its pods run (django#1357).

Measured, each file read in a new process: 20,000 products with every text, a height, a
formula and two links in each row, as Excel saves them, add 82 MB. What a sheet has
beside its rows adds nothing. Every limit reached at once, with an emoji in each text,
which makes all its letters take four bytes, adds 292 MB. The most found is 394 MB, two
million attributes with a different name each, as the parser keeps every name it has
seen.

The page names the columns that are not known, a file that another store exported (from its `_meta`; a CSV has none), and a
file that was applied already within a week. It also says what was taken for
granted: that a file without a Products sheet has more than one, and that a CSV was
read as cp1253, which is what any other old encoding would be read as too.

### The export of a WooCommerce shop

A shop that moves here uploads what WooCommerce's own **Products → Export** wrote.
`sources.opened` recognises it and hands on a `Table` with our columns, so what follows (the
checks, the names, the pictures, Apply, the undo, the files an import gives back) never knows
where a file came from. The facts are from WooCommerce's exporter
(`includes/export/class-wc-product-csv-exporter.php`), read at 11.4 and 11.5-dev, and from
real exports, `tests/fixtures/woocommerce`.

**It is one when** the first row has `Type`, `ID` or `SKU`, and two headings that only
WooCommerce writes (`headings.is_export`). WooCommerce translates its headings to the
language of who exports, and leaves in English those without a translation: a column is found
by its English or its Greek name, one table in `headings.py`. In another language the file is
one with unknown columns: export it again with the WordPress profile in English or Greek.

**What the file does not say is asked, never guessed.** The first check stops at the status
ASKING with `questions` (the tax classes found, with the number of products of each; the
attributes, when it has no brands), and the page shows them with nothing chosen: whether the
prices are with VAT, the rate of each tax class and of the products without tax, the language
of the texts, the attribute that is the brand. `imports.answer` keeps the `answers` and queues
the check again. An import that waits for answers holds up no other, and goes after its week
like one that waits for Apply.

The file is read twice, as a variation can stand before the product it takes from.

| In the file | Here |
|---|---|
| `simple` | a product |
| `variable` | a variant group with its name; no product |
| `variation` | a product of that group. What it leaves empty is its variable product's: texts, category, brand, tags, pictures, weight, sizes, tax class `parent`, and the attributes that no variation chooses by |
| `grouped`, `external`, `virtual`, `downloadable`, a plugin's type, a variable product without variations in the file | a row "Not imported" (LEFT_OUT) with the reason. It is no error: Apply goes past it |
| `ID` | `external_reference` `woo:<id>`, only where the product has none (`Table.only_fills`): the link to an ERP stays |
| `Published` | 1 leaves `active` alone: a new product follows the choice of the upload. Else hidden, and so are the variations of a product that is |
| `Regular price` | `price_gross` or `price`, by the answer. WooCommerce writes no mark for thousands, so `1,250` is 1.25 and nothing is unsure |
| `Sale price` and its dates | `discount_percent` while the sale is on, else 0. We have no end date and round to a hundredth of a percent: both are said |
| `Stock` | the number; below 0 is 0. Empty is not counted there: the stock is left alone, and a new product starts with 0. **A variation that shares the stock of its product has an empty cell too**: with a number on the variable product each variation gets it, with a warning to share it out |
| `Categories`, `Brands` | the first of the deepest paths; for a brand its last name. Others that are not above it are named |
| `Description` | the short one first. `\n` is a line break, and the paragraphs are made as WordPress makes them when it shows a text. Shortcodes and markup we do not publish are left out and named; pictures of the old shop are named |
| `Images` | the first `CATALOGUE_IMPORT_MAX_PICTURES_OF_ROW`; the pictures that variations share are fetched once |
| `GTIN, UPC, EAN, or ISBN` | `gtin` when it is valid, else a warning |
| `Weight (..)`, `Length (..)` | in kilograms and centimetres, by the unit in the heading |
| `Cost of goods` | `cost_price`, for an owner. With one on the variation and one on its product none is taken: the file does not say whether they add up |

Every other column that has something in it is named on the page with the number of its rows:
those we have no place for (upsells, purchase note, shipping class ...) and those of other
plugins (`Meta: ...`).

The same file again changes nothing. Two shops moved into one store share the numbers
`woo:<id>`: where the SKUs differ, the rows are errors; a product without a SKU is found by
its number alone, so look at what the preview says of it.

**Another shop system** gets a package beside `woocommerce/`, a value in `CatalogueSource` and
a branch in `sources.opened`; the step that asks is there.

While the first release with it rolls out, a worker of the release before can take such a
file. It refuses it or reads the few columns it knows, and shows it before anything changes:
upload it again once the rollout has ended.

### What a row means

- The product is found by `sku`, else by `external_reference`. A deleted product,
  two codes of two products and the same product in two rows are errors. A SKU is
  never changed.
- **An unknown code is a new product.** It needs a name in the store's language, a
  price (`price` or `price_gross`) and a VAT rate the store has. A code of digits
  that a product has with more or fewer zeros before it is an error, never a second
  product. The same new code in two rows is an error of both, also when only the zeros
  before it differ.
- A new product and a new category are hidden, unless "Show new products in the
  store" was ticked at the upload; `active` = 0 hides a product all the same. The
  address is made from the name when `slug` is empty.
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
  since. A changed one is set as written, over those sales too: one changed on both
  sides has a warning.
- A changed `stock` without a `stock_exported` is not refused, as a supplier's file or a
  stocktake has none, but it is set over the sales since the file was made
  (`sets_stock` on the row). The page says so beside Apply, with the number of products
  and the column that keeps the sales of the stocks left as they were.
- Until the import is applied, every row that sets a stock shows the stock of today
  beside it.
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
  except in `variant_group`, where it then only ties rows. A CSV has no `_meta`, so
  the page shows a group's title beside its number.
- A name that differs from one of the store only in accents or letter case is never
  matched: it is a new name, shown with the one it is close to. So is a path with a
  part in another language than the rest. An accent typed apart from its letter
  is the same name (`cells.tidy`). A new name is written in the store's language.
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

### Pictures

`images` holds the addresses, the main picture first, and `image_alt_<language>` the
text of each. **Nothing is fetched before Apply**: the preview shows the pictures now and
after, how many are to be fetched and from which sites.

- **Added** (the default): the new ones come after those the product has, and the first of
  the cell becomes the main one. **Replaced** ("Replace the pictures of a product"): the old
  ones go only once every one of the row is stored, so one that fails keeps them all.
- An address of the store's own media is that file, never a download, also when it is of
  another product. A file of another store is an outside address.
- A picture that the product has from the same address (`ProductImage.source_url`) is not
  fetched, unless "Fetch the pictures again" is ticked: then one that changed at its source
  takes the place of the old one, with its texts where the row gives none. The same bytes (`source_sha256`) are kept once.
- An empty cell changes nothing, and neither column can be emptied with `#CLEAR`. A text
  without its picture and one address twice are errors of the row. An address that can never
  be opened (another scheme or port, a password in it) costs that picture alone, with a
  warning, as does a new picture without a text.
- **What someone does to the pictures after the check stays**, as in every other column, also
  when a missing one is tried again days later. The row keeps what the check saw
  (`pictures_seen`): a picture added since, a text written since and another main one chosen
  since are left, and the row says so.

**After the rows.** `apply_catalogue_import` goes on with `fetching.go_on` once every row
is done. Each picture is a `CatalogueImportPicture` (WAITING, ADDED, THERE or FAILED with
the reason) and one short transaction: the download and the work on the image are outside
it, and in it the import must still go on and the product is locked and looked at again. So
a worker that died, a message twice or a deploy goes on at the next one. A failure that may
pass (a timeout) is tried once more, after the others. Each try is counted before its work
begins, so a picture whose work ends the worker or the task's time fails after the second,
and the others come. One that fails, fails alone. When a row has no more to wait for,
`arranging.Arrangement` puts its pictures in their places.

**A site that asks for fewer requests** (429, 503), or that does not answer
`pauses.FAILURES` times in a row, gets a pause: its pictures wait, a longer time each time
(`pauses.PAUSES`), and the others go on. Any answer, a 404 too, ends the count. After the
last pause its pictures fail and the page says so.

**"Try the missing pictures again"** on the page fetches those that failed and those that a
stop left, while the rows are there and until an undo.

**The turn.** One store fetches at a time on the platform (`fetching.TURN`, an advisory
lock like the check's, and another one, so no check waits for pictures): a decoded photo
takes as much memory as a check, under the same ceiling, and downloads must not hold every
worker process. A store fetches for `CHUNK_SECONDS`, the clock looked at after each picture, then leaves the turn for `PAUSE`, and
one that waits asks more often than that (`TURN_AGAIN_AFTER`).

**An address that someone else chose** is only ever opened by
[`safe_fetch`](safe-fetch.md). The page never says why it refused one: a private address, a
name that does not exist and a bad certificate all read "This address cannot be opened", as
an import would else be a way to look at the network from outside. No address goes to a log,
since it can carry a key.

| What | Limit |
|---|---|
| new pictures in a row | `CATALOGUE_IMPORT_MAX_PICTURES_OF_ROW`, 10; more is an error of the row |
| new pictures in a file | `CATALOGUE_IMPORT_MAX_PICTURES`, 20,000; more refuses the file |
| all that an import downloads | `CATALOGUE_IMPORT_MAX_PICTURES_BYTES`, 2 GB, also what was no picture, was there already or was cut off, and over all tries; the rest fail and say so |
| the media volume, which all stores share | with less than `CATALOGUE_IMPORT_MIN_FREE_PERCENT`, 15%, of it free an import stores no more; asked before each picture, and an error in the log tells the operators |
| at once, and of one site | `CATALOGUE_IMPORT_PICTURES_AT_ONCE`, 4, and `_AT_ONCE_OF_SITE`, 2 |
| one picture | the rule of every upload ([`image-uploads.md`](image-uploads.md)): JPEG, PNG, WebP or AVIF by its content, shrunk when too large, without a GPS position. No SVG from outside |

While the first release with pictures rolls out, a worker of the release before it can
take such an import. It does not know pictures, so it leaves them out or fails the rows that
have some: upload the file again once the rollout has ended.

Every stored file has a name of its own, so the media service's cache holds nothing old and
nothing is purged there.

### What is written

`changes.save_changes` locks the product and compares again. A column that is no
longer what the preview showed is left as it is and the row says "Changed
meanwhile". The price, its discount and its VAT stand or fall together, also with those
of the three that the row does not change (`beside` on the row): a discount approved
beside a price of 10 does not go on one of 30. So do the highlights of every language. It saves
only what changed, with `Product.save` (so the price records of
[`product-pricing.md`](product-pricing.md), the history with "catalogue import
#N" and the alerts are those of an edit by hand; a product that goes back on sale
gets its stock first, as shoppers are told against what they saw last) and
`StockManager.set_stock` (one stock log row). Hiding or showing a product, a new price
and a new category are one entry of the price records, however many of them a row has.
Anything else that changes a product by these columns uses it too.

The preview warns of a discount no earlier price can stand beside yet, on a row that
changes the price or shows the product again. A new category changes it too, as in a
save (`pricing.touches_price`): a promotion can cover it. One that is hidden is judged as if it
were shown now: a price it had while hidden never counts. Each is judged with the
promotions of the category its row moves it to; for a category the import is to make,
those of the nearest one above it.

`changes.create_product` makes a new product the same way: hidden unless `active` says
otherwise, its stock through `set_stock`. A row that fails leaves no product.

`making.make_names` looks again for each name before it makes it, holding its
`CatalogueImportName` locked: one that staff made after the check is used, one that is
ambiguous by now is left, and the rows that need it fail and say why. The names of the
store are read once for 200 names, so the database is asked for each once more before it
is made.

One file creates at most `CATALOGUE_IMPORT_MAX_NEW_NAMES` (10,000) brands, tags,
categories, attributes and values, else it is refused: every later import and export
reads all the names of the store. Apply has the memory ceiling of the check. An import
that meets it ends and says why: in a store with more than `imports.MANY_NAMES` names it
is those, whatever the file.

## Who

`product.view_product` exports, sees the store's jobs and downloads. A file has
the cost price only when a holder of `product.manage_cost_price` ticks it, and
only a holder can then download it. No address serves a file but
`CatalogueJobAdmin.download_view` and an import's `report_view`.

`product.import_catalogue` (ADMIN and OWNER) uploads, sees and applies an import.
The cost prices in a file are read only when a holder of
`product.manage_cost_price` uploads it. Someone else sees that there are some, not
what they are, and can neither download the import's files nor apply it.
