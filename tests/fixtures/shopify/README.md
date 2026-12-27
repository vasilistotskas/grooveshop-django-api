# Product files as Shopify writes them

No real shop's export: the products are invented and `make.py` writes the files
(`uv run python tests/fixtures/shopify/make.py`). What is Shopify's own in them was read on 27
December 2026:

- `products.csv`: the first row of the sample file `product_template.csv`
  (https://help.shopify.com/en/manual/products/import-export/using-csv), and how that file writes
  its values: `TRUE`, `Active`, `DENY`, an empty tracker for what is not counted, the type of a
  barcode before it. The sample's products are not copied.
- `products_older_names.csv`: the same products under the names that Shopify still takes, those of
  the samples of its partners (https://github.com/shopifypartners/product-csvs). A column that
  they do not have keeps its name of now.
