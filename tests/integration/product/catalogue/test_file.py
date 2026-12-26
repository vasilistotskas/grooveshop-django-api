"""What a catalogue file holds, in both formats."""

from __future__ import annotations

import io
import tempfile
from decimal import Decimal
from zipfile import ZipFile

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from djmoney.money import Money
from measurement.measures import Distance, Weight
from openpyxl import load_workbook
from openpyxl.worksheet._writer import WorksheetWriter

from product.catalogue import jobs, rows
from product.catalogue.cells import Ref
from product.catalogue.columns import COLUMNS
from product.catalogue.rows import Shared
from product.enum.catalogue import CatalogueFileFormat
from product.factories.product import ProductFactory
from product.models import (
    Attribute,
    AttributeValue,
    Brand,
    Product,
    ProductAttribute,
    ProductCategory,
    ProductHighlight,
    ProductImage,
    ProductVariantGroup,
)
from tag.models.tag import Tag
from tests.integration.product.catalogue.files import (
    cells_of,
    export,
    values_of,
)
from vat.models import Vat

FORMATS = pytest.mark.parametrize("file_format", list(CatalogueFileFormat))


def named(row, sort_order: int | None = None, **texts: dict[str, str]):
    """*row* saved with each field's text in each language."""
    for field, by_language in texts.items():
        for language, text in by_language.items():
            row.set_current_language(language)
            setattr(row, field, text)
    row.save()
    if sort_order is not None:
        # A new row goes last, whatever place it was given.
        type(row).objects.filter(pk=row.pk).update(sort_order=sort_order)
    return row


def value(attribute: Attribute, text: str, place: int) -> AttributeValue:
    return named(AttributeValue(attribute=attribute), place, value={"el": text})


@pytest.fixture
def mug() -> Product:
    """A product with every column filled, in what is hard to keep."""
    home = named(
        ProductCategory(slug="home"), name={"el": "Σπίτι", "en": "Home"}
    )
    mugs = named(
        ProductCategory(slug="mugs", parent=home), name={"el": "Κούπες > Φλ."}
    )
    group = named(ProductVariantGroup(), name={"el": "Κούπα", "en": "Mug"})
    vat, _created = Vat.objects.get_or_create(value=Decimal("24.0"))
    product = ProductFactory(
        sku="00123",
        external_reference="woo:7",
        slug="mug",
        price=Money(Decimal("12.50"), "EUR"),
        cost_price=Money(Decimal("4.10"), "EUR"),
        discount_percent=Decimal("7.50"),
        vat=vat,
        stock=8,
        low_stock_threshold=0,
        active=False,
        category=mugs,
        brand=Brand.objects.create(name="=Brand; A|B"),
        variant_group=group,
        gtin="05201234567890",
        mpn="",
        has_no_identifiers=False,
        weight=Weight(g=250),
        length=Distance(cm=7),
        width=Distance(cm=12.5),
        height=None,
        net_quantity=Decimal("0.33"),
        net_quantity_unit="l",
    )
    named(
        product,
        name={"el": 'Κούπα "Α"; 5€', "en": "=Mug, 'blue'"},
        description={"el": "<p>Μια\nκούπα; ζεστή</p>", "en": ""},
        feed_title={"el": "Κούπα 1,5"},
        seo_title={"en": "Mug"},
        seo_description={"el": "-10% τώρα"},
        seo_keywords={"el": "κούπα, καφές"},
    )
    colour = named(Attribute(), 2, name={"el": "Χρώμα: έξω"})
    size = named(Attribute(), 1, name={"el": "Μέγεθος"})
    for each in (
        value(colour, "Μπλε", 2),
        value(colour, "Κόκκινο|ροζ", 1),
        value(size, "M", 1),
    ):
        ProductAttribute.objects.create(product=product, attribute_value=each)
    for order, label in ((2, "δώρο"), (1, "a|b")):
        product.tags.create(tag=named(Tag(), order, label={"el": label}))
    for order, name, main, alt in (
        (0, "a.png", False, {"el": "πλάι"}),
        (1, "κούπα.png", True, {"el": "μπροστά", "en": "front"}),
    ):
        named(
            ProductImage(
                product=product,
                image=f"uploads/products/{name}",
                is_main=main,
                sort_order=order,
            ),
            alt_text=alt,
        )
    for order, texts in enumerate(
        ({"el": "Αντέχει", "en": "Tough"}, {"el": "Ελαφριά"})
    ):
        named(ProductHighlight(product=product, sort_order=order), text=texts)
    return Product.objects.get(pk=product.pk)


def everything(mug: Product) -> dict[str, object]:
    pictures = "http://localhost:8000/media/catalogue_store/uploads/products"
    return {
        "sku": "00123",
        "external_reference": "woo:7",
        "name_el": 'Κούπα "Α"; 5€',
        "name_en": "=Mug, 'blue'",
        "slug": "mug",
        "description_el": "<p>Μια\nκούπα; ζεστή</p>",
        "description_en": "",
        "price": Decimal("12.50"),
        "price_gross": Decimal("15.50"),
        "discount_percent": Decimal("7.50"),
        "vat": Decimal(24),
        "cost_price": Decimal("4.10"),
        "stock": 8,
        "stock_exported": 8,
        "low_stock_threshold": 0,
        "active": False,
        "category": ["Σπίτι", "Κούπες > Φλ."],
        "brand": "=Brand; A|B",
        "attributes": [
            ("Μέγεθος", ["M"]),
            ("Χρώμα: έξω", ["Κόκκινο|ροζ", "Μπλε"]),
        ],
        "variant_group": Ref(mug.variant_group_id),
        "variant_group_name_el": "Κούπα",
        "variant_group_name_en": "Mug",
        "tags": ["a|b", "δώρο"],
        "images": [
            f"{pictures}/%CE%BA%CE%BF%CF%8D%CF%80%CE%B1.png",
            f"{pictures}/a.png",
        ],
        "image_alt_el": ["μπροστά", "πλάι"],
        "image_alt_en": ["front", ""],
        "highlights_el": ["Αντέχει", "Ελαφριά"],
        "highlights_en": ["Tough", ""],
        "feed_title_el": "Κούπα 1,5",
        "feed_title_en": "",
        "seo_title_el": "",
        "seo_title_en": "Mug",
        "seo_description_el": "-10% τώρα",
        "seo_description_en": "",
        "seo_keywords_el": "κούπα, καφές",
        "seo_keywords_en": "",
        "gtin": "05201234567890",
        "mpn": "",
        "no_identifiers": False,
        "weight_kg": Decimal("0.25"),
        "length_cm": Decimal(7),
        "width_cm": Decimal("12.5"),
        "height_cm": None,
        "net_quantity": Decimal("0.33"),
        "net_quantity_unit": "l",
    }


@FORMATS
def test_every_column_is_read_back_as_it_was(mug, owner, file_format):
    job = export(owner, [mug], file_format, with_cost_price=True)

    [read] = values_of(job)

    assert read == everything(mug)
    assert list(read) == [column.key for column in COLUMNS]


def test_a_code_is_a_text_and_a_formula_is_not_one(mug, owner):
    job = export(owner, [mug])

    with job.file.open("rb") as file:
        sheet = load_workbook(io.BytesIO(file.read()))["Products"]
    cells = {key.value: cell for key, cell in zip(*sheet.rows, strict=True)}

    assert (cells["sku"].data_type, cells["sku"].number_format) == ("s", "@")
    assert (cells["name_en"].data_type, cells["name_en"].value) == (
        "s",
        "=Mug, 'blue'",
    )
    assert (cells["price"].data_type, cells["price"].number_format) == (
        "n",
        "0.00",
    )


def test_the_csv_is_the_one_a_greek_spreadsheet_expects(mug, owner):
    job = export(owner, [mug], CatalogueFileFormat.CSV)

    with job.file.open("rb") as file:
        content = file.read()
    [cells] = cells_of(job)

    assert content.startswith('﻿"sku";"external_reference";'.encode())
    assert (cells["price"], cells["vat"], cells["active"]) == (
        "12,5",
        "24",
        "0",
    )
    assert cells["name_en"] == "'=Mug, 'blue'"


@FORMATS
def test_the_cost_price_is_there_only_when_asked_for(mug, owner, file_format):
    [cells] = cells_of(export(owner, [mug], file_format))

    assert "cost_price" not in cells
    assert not {"4,1", "4.1", 4.1} & set(cells.values())


@pytest.mark.parametrize(("length", "left_out"), [(32_767, 0), (32_768, 1)])
def test_a_text_too_long_for_excel_is_left_out_whole(
    mug, owner, length, left_out
):
    text = "α" * length
    named(mug, description={"el": text})

    job = export(owner, [mug])
    in_csv = export(owner, [mug], CatalogueFileFormat.CSV)

    [xlsx], [csv_] = values_of(job), values_of(in_csv)
    assert job.texts_left_out == left_out
    assert xlsx["description_el"] == ("" if left_out else text)
    assert (in_csv.texts_left_out, csv_["description_el"]) == (0, text)


def test_a_name_missing_in_the_stores_language_is_taken_from_another(
    owner, mug
):
    only_english = named(ProductCategory(slug="garden"), name={"en": "Garden"})
    nameless = ProductCategory.objects.create(
        slug="nameless", parent=only_english
    )
    Product.objects.filter(pk=mug.pk).update(category=nameless)

    [read] = values_of(export(owner, [mug]))

    assert read["category"] == [Ref(nameless.pk)]

    Product.objects.filter(pk=mug.pk).update(category=only_english)
    [read] = values_of(export(owner, [mug]))

    assert read["category"] == ["Garden"]


def test_an_empty_name_in_the_stores_language_is_no_name(owner, mug):
    garden = named(
        ProductCategory(slug="garden"), name={"el": "", "en": "Garden"}
    )
    Product.objects.filter(pk=mug.pk).update(category=garden)

    [read] = values_of(export(owner, [mug]))

    assert read["category"] == ["Garden"]


def add_category(product: Product) -> None:
    product.category = named(ProductCategory(slug="new"), name={"el": "Νέα"})
    product.save(update_fields=["category"])


def add_attribute(product: Product) -> None:
    material = named(Attribute(), name={"el": "Υλικό"})
    ProductAttribute.objects.create(
        product=product, attribute_value=value(material, "Πηλός", 1)
    )


def add_tag(product: Product) -> None:
    product.tags.create(tag=named(Tag(), label={"el": "νέο"}))


@pytest.mark.parametrize(
    ("add", "column", "read", "listed"),
    [
        (add_category, "category", ["Νέα"], "Νέα"),
        (
            add_attribute,
            "attributes",
            [("Υλικό", ["Πηλός"])],
            "Υλικό: Πηλός",
        ),
        (add_tag, "tags", ["νέο"], "νέο"),
    ],
)
def test_what_is_added_while_the_file_is_written_is_in_it(
    owner, monkeypatch, add, column, read, listed
):
    first, second = ProductFactory(), ProductFactory()
    monkeypatch.setattr(rows, "CHUNK", 1)
    products = rows._products

    def added_before_the_second(ids):
        if list(ids) == [second.pk]:
            add(second)
        return products(ids)

    monkeypatch.setattr(rows, "_products", added_before_the_second)

    job = export(owner, [first, second])

    assert values_of(job)[1][column] == read
    with job.file.open("rb") as file:
        lists = load_workbook(io.BytesIO(file.read()))["Lists"]
    assert listed in {
        cell for row in lists.iter_rows(values_only=True) for cell in row
    }


def test_what_is_added_between_two_reads_of_the_names_is_in_the_file(owner):
    product = ProductFactory()
    tables = [
        f'FROM "{model._meta.db_table}"'
        for model in (Attribute, AttributeValue)
    ]
    added = []

    def add_after_the_first(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if not added and any(table in sql for table in tables):
            added.append(True)
            # Its own cursor: the names' query is still being read.
            add_attribute(product)
        return result

    with connection.execute_wrapper(add_after_the_first):
        [read] = values_of(export(owner, [product]))

    assert added
    assert read["attributes"] == [("Υλικό", ["Πηλός"])]


def test_the_other_sheets_explain_the_file(mug, owner):
    job = export(owner, [mug], language="el")

    with job.file.open("rb") as file:
        workbook = load_workbook(io.BytesIO(file.read()))
    lists = [
        [cell for cell in column if cell is not None]
        for column in workbook["Λίστες"].iter_cols(values_only=True)
    ]
    explained = [
        row[0] for row in workbook["Οδηγίες"].iter_rows(values_only=True)
    ]
    meta = dict(workbook["_meta"].iter_rows(values_only=True))

    assert workbook.sheetnames == ["Products", "Οδηγίες", "Λίστες", "_meta"]
    assert workbook["_meta"].sheet_state == "hidden"
    assert (meta["contract_version"], meta["languages"]) == (1, "el,en")
    assert set(cells_of(job)[0]) <= set(explained)
    assert [column[0] for column in lists] == [
        "vat",
        "category",
        "brand",
        "attributes",
        "tags",
    ]
    assert r"Σπίτι > Κούπες \> Φλ." in lists[1]
    assert r"Χρώμα\: έξω: Κόκκινο\|ροζ | Μπλε" in lists[3]


def test_a_deleted_product_is_not_in_the_file(mug, owner):
    kept = ProductFactory()
    gone = ProductFactory()
    gone.delete()

    job = export(owner, [mug, gone, kept])

    assert [row["sku"] for row in cells_of(job)] == ["00123", kept.sku]
    assert (job.total, job.done) == (3, 2)


def test_a_chunk_costs_the_same_whatever_it_holds(mug, owner, monkeypatch):
    def queries(products) -> int:
        with CaptureQueriesContext(
            connection,
        ) as captured:
            export(owner, products)
        return len(captured)

    products = ProductFactory.create_batch(12, num_images=1, num_tags=1)
    one, many = queries([mug]), queries([mug, *products])
    assert one == many

    monkeypatch.setattr(rows, "CHUNK", 5)
    [chunk_cost] = {
        queries([mug, *products[:count]]) - many for count in (5, 9)
    }
    assert queries([mug, *products]) == many + 2 * chunk_cost


def test_what_products_share_costs_the_same_for_more_of_it(owner):
    def queries() -> int:
        with CaptureQueriesContext(connection) as captured:
            Shared.load()
        return len(captured)

    def more(language: str) -> None:
        for number in range(3):
            slug = f"{language}-{number}"
            named(ProductCategory(slug=slug), name={language: slug})
            named(Tag(), label={language: slug})
            colour = named(Attribute(), name={language: slug})
            named(AttributeValue(attribute=colour), value={language: slug})

    more("el")
    few = queries()
    more("en")

    assert queries() == few


@FORMATS
@pytest.mark.parametrize(
    ("cost", "read"),
    [(Money(0, "EUR"), Decimal(0)), (None, None)],
    ids=["free", "unknown"],
)
def test_a_cost_price_of_zero_is_not_an_unknown_one(
    owner, file_format, cost, read
):
    product = ProductFactory(cost_price=cost)

    job = export(owner, [product], file_format, with_cost_price=True)

    [row] = values_of(job)
    assert row["cost_price"] == read


def _chunks_fail(monkeypatch):
    def rows_then_nothing(product_ids, shared):
        yield from rows.rows(product_ids, shared)
        raise OSError("the export failed")

    monkeypatch.setattr(jobs, "rows", rows_then_nothing)


def _a_row_fails(monkeypatch):
    write_row = WorksheetWriter.write_row

    def only_the_first(writer, xf, row, row_idx):
        if row_idx == 2:
            raise OSError("the export failed")
        write_row(writer, xf, row, row_idx)

    monkeypatch.setattr(WorksheetWriter, "write_row", only_the_first)


def _the_save_fails(monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("the export failed")

    monkeypatch.setattr(ZipFile, "write", refuse)


def _the_sheets_do_not_close(monkeypatch):
    def refuse(writer):
        raise OSError("a sheet did not close")

    _chunks_fail(monkeypatch)
    monkeypatch.setattr(WorksheetWriter, "write_tail", refuse)


@pytest.mark.parametrize(
    "failure",
    [_chunks_fail, _a_row_fails, _the_save_fails, _the_sheets_do_not_close],
)
def test_a_failed_export_leaves_no_temporary_file(
    owner, tmp_path, monkeypatch, failure
):
    job = jobs.request_export(
        owner,
        [ProductFactory().pk, ProductFactory().pk],
        file_format=CatalogueFileFormat.XLSX,
        with_cost_price=False,
        language="en",
    )
    claimed = jobs.claim(job.pk, retrying=False)
    assert claimed is not None
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    failure(monkeypatch)

    with pytest.raises(OSError, match="the export failed"):
        jobs.write_export(claimed)

    assert list(tmp_path.iterdir()) == []


@FORMATS
def test_what_xml_cannot_hold_never_spoils_the_file(mug, owner, file_format):
    named(mug, name={"el": "a\ufffeb\uffffc\x0bd"})

    [read] = values_of(export(owner, [mug], file_format))

    assert read["name_el"] == "abcd"


@FORMATS
def test_a_text_that_looks_like_a_coded_character(mug, owner, file_format):
    named(mug, name={"el": "size _x0041_ and _x005F_"})

    job = export(owner, [mug], file_format)

    [read] = values_of(job)
    assert read["name_el"] == "size _x0041_ and _x005F_"
    if file_format == CatalogueFileFormat.XLSX:
        [raw] = cells_of(job)
        assert raw["name_el"] == "size _x005F_x0041_ and _x005F_x005F_"
