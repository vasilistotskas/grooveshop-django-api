# The files of a Shopify shop

Part of the import of [`catalogue-files.md`](catalogue-files.md); what every shop system's file
goes through is in [`catalogue-woocommerce.md`](catalogue-woocommerce.md): it is recognised,
asks what it does not say, and becomes a `Table` with our columns.

**What the facts rest on** (read on 27 December 2026): Shopify's help on the
[product CSV](https://help.shopify.com/en/manual/products/import-export/using-csv) with its sample
file `product_template.csv`, the [changelog](https://changelog.shopify.com/posts/multiple-barcodes-in-variants)
of September 2026 on barcodes, and for the older names the
[samples of its partners](https://github.com/shopifypartners/product-csvs). No real shop's export
was at hand: a merchant's own file is the first proof of it. Two things rest on less.
`Standardized Product Type` and `Custom Product Type` are in none of those samples, only in copies
of an older help page. That an apostrophe stands before a code of digits (`'00123`) is what
merchants report of their exports.

## The product file

**It is one when** the first row has `URL handle` or `Handle`, and two more that a supplier's list
is not likely to have (`headings.is_export`); the options count as one. Shopify writes its headings in English for everybody. It
renamed most of them and still takes the older ones, so one table in `headings.py` has both.

A product is all the rows with its handle. **The first has what all of them share**: the title,
the texts, the names of the options. Each next one is a variant, a picture, or both. The file is
read twice, as the first reading finds the pictures and how many variants there are.

| In the file | Here |
|---|---|
| a product whose only option is `Default Title` | a product |
| any other | a variant group with its title, and a product for each variant: `Title - Red, S`, with its options as `attributes` |
| `Gift card` true; `Requires shipping` false (a file, a service) | a row "Not imported" (LEFT_OUT) with the reason |
| `URL handle` and the values of the options | `external_reference` `shopify:<handle>/<value>/<value>`, without values for a product without options, and only where the product has none (`Table.only_fills`) |
| `Status`, `Published on online store` | hidden unless the one is `active` and the other true. One that is shown there leaves `active` alone: a new product follows the choice of the upload |
| `Price`, `Compare-at price` | the higher one is `price_gross` or `price`, by the answer, and the difference `discount_percent`. A lower or equal `Compare-at price` is no discount |
| `Charge tax` | the rate chosen for the taxed products; for those without tax the one chosen for them, with a warning on each |
| `Inventory quantity` | the number; below 0 is 0. **With an empty `Inventory tracker` Shopify does not count it**, whatever number stands beside: the stock is left alone, and a new product starts with 0 |
| `Variant Barcodes` | the first that is a valid GTIN: `gtin`. Else the first of all, as `mpn`, with a warning. The type before a barcode (`ean:`) goes, and so do the hyphens of an `isbn:` |
| `Vendor`, `Type`, `Tags` | `brand`, `category` (one level), `tags` |
| `Product image URL`, `Variant image URL` | the variant's own picture first, then those of the product by `Image position`, as many as `CATALOGUE_IMPORT_MAX_PICTURES_OF_ROW` |
| `SEO title`, `SEO description`, `Image alt text` | the same. One that is longer than fits here is not taken over, and that is said |
| `Weight value (grams)` | in kilograms. 0 is what Shopify writes when nobody gave one, so it changes nothing |
| `Packed product length`, `width`, `height` | in centimetres, by `Packed product dimension unit`. Without a unit they are not taken over |
| `Cost per item` | `cost_price`, for an owner |

**Shopify writes one mark in a number, the point of its decimals**, and prices with two of them.
So `1,250` or `1.250` in a price is what a spreadsheet made of one, and can be two numbers: it is
an error of the row, in `Compare-at price` and `Cost per item` too. (WooCommerce writes a decimal
comma itself in some shops, so there `1,250` is 1.25.) In a weight or a size the row says how a
comma was read.

**A file cut in the middle of a product** has rows without their first one. Nothing of them can be
trusted: the options have no names, and a picture alone would become the main one. They are errors
that say to keep the rows of a product together. The limit of a file counts rows, not products.

**A shop with more than one location** has no `Inventory quantity` in this file, and the page says
so.

Every other column that has something in it is named on the page with the number of its rows: the
prices of a market (`Price / <market>`, `Included / <market>`), metafields, the price per unit, and
what your store has no place for (`Product category`, Shopify's own tree, or
`Google Shopping / ...`).

The same file again changes nothing, under the new names or the older ones. A shop that came from
WooCommerce before keeps its `woo:<id>`, and its products are found by their SKU.
