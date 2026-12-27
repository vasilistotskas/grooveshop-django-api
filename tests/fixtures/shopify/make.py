"""Writes the two product files beside it. The products are invented; the
headings are those of Shopify's own files (README.md)."""

import csv
from pathlib import Path

#: The first row of Shopify's sample file, ``product_template.csv``.
NOW = [
    "Title",
    "URL handle",
    "Description",
    "Vendor",
    "Product category",
    "Type",
    "Tags",
    "Published on online store",
    "Status",
    "SKU",
    "Variant Barcodes",
    "Option1 name",
    "Option1 value",
    "Option1 Linked To",
    "Option2 name",
    "Option2 value",
    "Option2 Linked To",
    "Option3 name",
    "Option3 value",
    "Option3 Linked To",
    "Price",
    "Compare-at price",
    "Cost per item",
    "Charge tax",
    "Tax code",
    "Unit price total measure",
    "Unit price total measure unit",
    "Unit price base measure",
    "Unit price base measure unit",
    "Inventory tracker",
    "Inventory quantity",
    "Continue selling when out of stock",
    "Weight value (grams)",
    "Weight unit for display",
    "Requires shipping",
    "Fulfillment service",
    "Product image URL",
    "Image position",
    "Image alt text",
    "Variant image URL",
    "Gift card",
    "SEO title",
    "SEO description",
    "Color (product.metafields.shopify.color-pattern)",
    "Google Shopping / Google product category",
    "Google Shopping / Gender",
    "Google Shopping / Age group",
    "Google Shopping / Manufacturer part number (MPN)",
    "Google Shopping / Ad group name",
    "Google Shopping / Ads labels",
    "Google Shopping / Condition",
    "Google Shopping / Custom product",
    "Google Shopping / Custom label 0",
    "Google Shopping / Custom label 1",
    "Google Shopping / Custom label 2",
    "Google Shopping / Custom label 3",
    "Google Shopping / Custom label 4",
    "Packed product length",
    "Packed product width",
    "Packed product height",
    "Packed product dimension unit",
]
#: The columns that have an older name, by the one of now: those of
#: ``home-and-garden.csv`` of Shopify's partners.
OLDER = {
    "URL handle": "Handle",
    "Description": "Body (HTML)",
    "Published on online store": "Published",
    "SKU": "Variant SKU",
    "Variant Barcodes": "Variant Barcode",
    "Price": "Variant Price",
    "Compare-at price": "Variant Compare At Price",
    "Charge tax": "Variant Taxable",
    "Tax code": "Variant Tax Code",
    "Inventory tracker": "Variant Inventory Tracker",
    "Inventory quantity": "Variant Inventory Qty",
    "Continue selling when out of stock": "Variant Inventory Policy",
    "Weight value (grams)": "Variant Grams",
    "Weight unit for display": "Variant Weight Unit",
    "Requires shipping": "Variant Requires Shipping",
    "Fulfillment service": "Variant Fulfillment Service",
    "Product image URL": "Image Src",
    "Variant image URL": "Variant Image",
}

VARIANT = {
    "Charge tax": "TRUE",
    "Inventory tracker": "shopify",
    "Continue selling when out of stock": "DENY",
    "Weight unit for display": "g",
    "Requires shipping": "TRUE",
    "Fulfillment service": "manual",
}
PRODUCT = VARIANT | {
    "Published on online store": "TRUE",
    "Status": "Active",
    "Gift card": "FALSE",
}
ONE = {"Option1 name": "Title", "Option1 value": "Default Title"}
MUG = {"URL handle": "stoneware-mug"}
TOTE = {"URL handle": "linen-tote"}
GUIDE = {
    "URL handle": "knitting-guide",
    "Price": "9.99",
    "Charge tax": "TRUE",
    "Continue selling when out of stock": "CONTINUE",
    "Requires shipping": "FALSE",
}
SITE = "https://shop.example.com/cdn"

ROWS = [
    PRODUCT
    | MUG
    | ONE
    | {
        "Title": "Stoneware Mug",
        "Description": "<p>Handmade 300 ml mug.</p>",
        "Vendor": "ClayWorks",
        "Product category": "Home & Garden > Kitchen & Dining",
        "Type": "Mugs",
        "Tags": "ceramic, handmade",
        "SKU": "MUG-01",
        "Variant Barcodes": "ean:5201234567894; upc:036000291452",
        "Price": "18.00",
        "Compare-at price": "24.00",
        "Cost per item": "6.50",
        "Inventory quantity": "12",
        "Weight value (grams)": "350",
        "Product image URL": f"{SITE}/mug-1.png",
        "Image position": "1",
        "Image alt text": "Mug front",
        "SEO title": "Stoneware Mug SEO",
        "SEO description": "Handmade mug for coffee.",
        "Color (product.metafields.shopify.color-pattern)": "sand",
        "Google Shopping / Condition": "New",
        "Packed product length": "12",
        "Packed product width": "9",
        "Packed product height": "10",
        "Packed product dimension unit": "cm",
    },
    MUG
    | {
        "Product image URL": f"{SITE}/mug-2.png",
        "Image position": "2",
        "Image alt text": "Mug side",
    },
    PRODUCT
    | TOTE
    | {
        "Title": "Linen Tote",
        "Description": "<p>Woven tote bag.</p>",
        "Vendor": "WeaveCo",
        "Type": "Bags",
        "Tags": "linen",
        "Option1 name": "Color",
        "Option1 value": "Red",
        "Option1 Linked To": "product.metafields.shopify.color-pattern",
        "Option2 name": "Size",
        "Option2 value": "S",
        "SKU": "TOTE-R-S",
        "Variant Barcodes": "WV-100",
        "Price": "20.00",
        "Inventory quantity": "5",
        "Weight value (grams)": "220",
        "Product image URL": f"{SITE}/tote-all.png",
        "Image position": "1",
        "Image alt text": "All the totes",
        "Variant image URL": f"{SITE}/tote-red.png",
    },
    VARIANT
    | TOTE
    | {
        "Option1 value": "Red",
        "Option2 value": "M",
        "SKU": "TOTE-R-M",
        "Price": "22.00",
        "Inventory quantity": "7",
        "Weight value (grams)": "240",
        "Product image URL": f"{SITE}/tote-red.png",
        "Image position": "2",
        "Image alt text": "Red tote",
        "Variant image URL": f"{SITE}/tote-red.png",
    },
    VARIANT
    | TOTE
    | {
        "Option1 value": "Blue",
        "Option2 value": "S",
        "SKU": "TOTE-B-S",
        "Price": "20.00",
        "Inventory quantity": "4",
        "Weight value (grams)": "0",
        "Product image URL": f"{SITE}/tote-blue.png",
        "Image position": "3",
        "Image alt text": "Blue tote",
        "Variant image URL": f"{SITE}/tote-blue.png",
    },
    PRODUCT
    | ONE
    | {
        "URL handle": "craft-book",
        "Title": "Craft Book",
        "Vendor": "StudioPress",
        "Type": "Books",
        "Status": "Draft",
        "SKU": "BOOK-01",
        "Variant Barcodes": "isbn:978-960-7037-01-5",
        "Price": "15.00",
        "Charge tax": "FALSE",
        "Inventory quantity": "-2",
        "Weight value (grams)": "500",
    },
    PRODUCT
    | ONE
    | {
        "URL handle": "beeswax-candle",
        "Title": "Beeswax Candle",
        "Vendor": "ClayWorks",
        "Type": "Candles",
        "SKU": "CANDLE",
        "Price": "8.00",
        "Unit price total measure": "250.00",
        "Unit price total measure unit": "g",
        "Unit price base measure": "100.00",
        "Unit price base measure unit": "g",
        # Not counted: the number says nothing then.
        "Inventory tracker": "",
        "Inventory quantity": "0",
    },
    PRODUCT
    | GUIDE
    | {
        "Title": "Knitting Guide",
        "Option1 name": "Format",
        "Option1 value": "PDF",
        "Inventory tracker": "",
        "SKU": "GUIDE-PDF",
    },
    GUIDE | {"Option1 value": "Audio", "SKU": ""},
    PRODUCT
    | ONE
    | {
        "URL handle": "gift-card",
        "Title": "Gift Card",
        "Vendor": "ClayWorks",
        "SKU": "GIFT-50",
        "Price": "50.00",
        "Charge tax": "FALSE",
        "Requires shipping": "FALSE",
        "Gift card": "TRUE",
    },
]


def write(name: str, headings: list[str]) -> None:
    path = Path(__file__).with_name(name)
    with path.open("w", encoding="utf-8", newline="") as file:
        table = csv.writer(file, lineterminator="\n")
        table.writerow(headings)
        table.writerows([row.get(each, "") for each in NOW] for row in ROWS)


if __name__ == "__main__":
    assert {key for row in ROWS for key in row} <= set(NOW)
    write("products.csv", NOW)
    write("products_older_names.csv", [OLDER.get(each, each) for each in NOW])
