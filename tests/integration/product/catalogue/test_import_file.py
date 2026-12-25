"""Which files are read, how, and which are refused (cases A)."""

from __future__ import annotations

import io
import re
import resource
import tracemalloc
import zipfile
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.utils import get_column_letter

from product.catalogue import imports, reading
from product.catalogue.reading import FileRefused
from product.enum.catalogue import CatalogueFileFormat, CatalogueJobStatus
from product.factories.product import ProductFactory
from product.models import CatalogueImport, Product
from tests.integration.product.catalogue.files import export
from tests.integration.product.catalogue.uploads import (
    csv_file,
    rows_of,
    saved,
    uploaded,
    xlsx_file,
)

HEAD = ["sku", "price", "name_el"]
TOO_MUCH_BESIDE = "The file has too much beside the products: cell formats,"
TOO_LARGE = "The file is too large to be read. Upload it in parts."


@pytest.fixture
def mug() -> Product:
    product = ProductFactory(
        sku="mug", price=Decimal("10.00"), discount_percent=0
    )
    product.set_current_language("el")
    product.name = "Κούπα"
    product.save()
    return product


def read(owner, content: bytes) -> dict:
    """The changes of the one row of *content*."""
    [row] = rows_of(uploaded(owner, content))
    assert row.problems == []
    return row.changes


@pytest.mark.parametrize(
    "content",
    [
        csv_file(HEAD, ["mug", "12,50", "Ποτήρι ά"], encoding="cp1253"),
        csv_file(HEAD, ["mug", "12,50", "Ποτήρι ά"]),
        csv_file(HEAD, ["mug", "12,50", "Ποτήρι ά"], encoding="utf-8-sig"),
        csv_file(
            HEAD,
            ["mug", "12,50", "Ποτήρι ά"],
            separator="\t",
            encoding="utf-16",
        ),
        csv_file(HEAD, ["mug", "12,50", "Ποτήρι ά"], separator=","),
        csv_file(HEAD, ["mug", "12.50", "Ποτήρι ά"], separator=","),
        xlsx_file(HEAD, ["mug", 12.5, "Ποτήρι ά"]),
        xlsx_file(HEAD, ["mug", 12.5, "Ποτήρι ά"], title="Φύλλο1"),
        xlsx_file(["SKU ", "Price", "NAME_EL"], ["mug", "12,5", "Ποτήρι ά"]),
        xlsx_file(
            [*HEAD, None, None], ["mug", 12.5, "Ποτήρι ά"], [None], [" ", ""]
        ),
    ],
    ids=[
        "excel-greek",
        "utf-8",
        "utf-8-mark",
        "unicode-text",
        "sheets-greek",
        "sheets-english",
        "xlsx",
        "xlsx-other-sheet-name",
        "headings-in-capitals",
        "blank-rows-and-columns",
    ],
)
def test_the_same_products_from_any_spreadsheet(owner, mug, content):
    assert read(owner, content) == {
        "price": ["10", "12.5"],
        "name_el": ["Κούπα", "Ποτήρι ά"],
    }


@pytest.mark.parametrize("file_format", list(CatalogueFileFormat))
def test_our_own_file_changes_nothing(owner, file_format):
    products = ProductFactory.create_batch(3, num_images=1, num_tags=1)
    Product.objects.filter(pk=products[0].pk).update(stock=3)
    job = export(owner, products, file_format, with_cost_price=True)
    Product.objects.filter(pk=products[0].pk).update(stock=1)

    this = uploaded(owner, job.file.read(), may_set_cost=True)

    assert this.refusal == ""
    assert [(row.action, row.problems) for row in rows_of(this)] == [
        ("UNCHANGED", [])
    ] * 3
    assert (this.to_update, this.unchanged) == (0, 3)
    [notice] = this.notices
    assert notice["text"].startswith("Not imported yet: images, image_alt_el")
    assert notice["serious"] is False


def test_a_formula_kept_a_text_is_no_change_in_another_kind_of_file(owner, mug):
    mug.name = "=Mug"
    mug.save()

    assert read(owner, xlsx_file(HEAD, ["mug", None, "'=Mug"])) == {}


def test_a_line_break_as_excel_writes_it(owner, mug):
    mug.description = "<p>a\nb</p>"
    mug.save()
    content = xlsx_file(
        ["sku", "description_el"], ["mug", "<p>a_x000D_\nb</p>"]
    )

    assert read(owner, content) == {}


def test_a_text_that_looks_like_a_coded_character(owner, mug):
    mug.name = "size _x0041_"
    mug.save()
    content = export(owner, [mug]).file.read()

    [row] = rows_of(uploaded(owner, content))

    assert (row.action, row.changes) == ("UNCHANGED", {})


def refusal(owner, content: bytes) -> str:
    this = uploaded(owner, content)
    assert this.job.status == CatalogueJobStatus.FAILED
    assert this.job.error_code == "REFUSED"
    assert this.is_busy is False
    return this.refusal


def ods() -> bytes:
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr("mimetype", "application/vnd.oasis.opendocument")
    return content.getvalue()


@pytest.mark.parametrize(
    ("content", "why"),
    [
        (b"", "The file is empty."),
        (b"\n\n", "The file is empty."),
        (b"\xef\xbb\xbfsku;price\nmug;\xce", "The file cannot be read."),
        (b"sku;price\n\x81\x8d;1", "The file cannot be read."),
        (b'sku;price\n"mug;1', "The file cannot be read."),
        (b"PK\x03\x04 nothing", "The file cannot be read."),
        (ods(), "This is not an Excel (XLSX) or a CSV file."),
        (b"%PDF-1.7 text", "The first row must name the columns"),
        (csv_file(["name_el"], ["Κούπα"]), "The first row must name"),
        (
            csv_file(["sku", "images"], ["mug", "a.jpg"]),
            "The file has no column that can be imported yet.",
        ),
        (
            csv_file(["sku", "price", "Price"], ["mug", 1, 2]),
            "Two columns have the same name in the first row: price.",
        ),
        (csv_file(["sku", "price"]), "The file has no products."),
        (
            csv_file(["sku", *(f"c{n}" for n in range(200))]),
            "The file has more than 200 columns.",
        ),
        (
            xlsx_file(["sku", "price"], ["mug", 1], contract_version=2),
            "This file was exported by a newer version.",
        ),
    ],
)
def test_a_file_that_cannot_be_imported_is_refused_in_words(
    owner, content, why
):
    assert refusal(owner, content).startswith(why)


def test_an_old_excel_file_is_refused_at_the_upload(owner):
    with pytest.raises(FileRefused, match="old Excel file"):
        uploaded(owner, b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 100)
    assert CatalogueImport.objects.count() == 0


def test_one_row_too_many(owner, mug, settings):
    settings.CATALOGUE_IMPORT_MAX_ROWS = 2
    blank = ["", ""]
    rows = [["sku", "price"], ["mug", 1], blank, ["b", 1]]

    assert uploaded(owner, csv_file(*rows)).rows_total == 2
    assert refusal(owner, csv_file(*rows, ["c", 1])) == (
        "The file has more than 2 products. Upload it in parts."
    )


def test_a_file_that_unpacks_to_too_much(owner, settings):
    content = xlsx_file(["sku", "price"], ["mug", 1])
    settings.CATALOGUE_IMPORT_MAX_UNPACKED_BYTES = 100

    assert refusal(owner, content) == TOO_LARGE


def with_parts(content: bytes, **added: bytes) -> bytes:
    """The XLSX *content* with more before the end of some elements, by the
    element's name."""
    out = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(content)) as old,
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as new,
    ):
        for part in old.namelist():
            data = old.read(part)
            for element, more in added.items():
                end = f"</{element}>".encode()
                data = data.replace(end, more + end)
            new.writestr(part, data)
    return out.getvalue()


def with_shared_strings(texts: list[str]) -> bytes:
    """An XLSX as Excel saves one: the texts apart from their cells."""
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    content = with_parts(
        xlsx_file(["sku", "price"], ["mug", 5]),
        Types=(
            b'<Override PartName="/xl/sharedStrings.xml" ContentType="'
            b"application/vnd.openxmlformats-officedocument.spreadsheetml."
            b'sharedStrings+xml"/>'
        ),
        sheetData=(
            b'<row r="3"><c r="A3" t="s"><v>1</v></c>'
            b'<c r="B3"><v>6</v></c></row>'
        ),
    )
    strings = "".join(f"<si><t>{text}</t></si>" for text in texts)
    out = io.BytesIO(content)
    with zipfile.ZipFile(out, "a", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "xl/sharedStrings.xml", f'<sst xmlns="{main}">{strings}</sst>'
        )
    return out.getvalue()


MB = 1 << 20
FORMULA = b'<row r="3"><c r="A3"><f>1+1</f><v>2</v></c></row>'


def beside(
    *, formats: int = 0, empty_cells: int = 0, attributes: int = 0
) -> bytes:
    """Two products with a formula, so that the sheet is read twice at once,
    and what weighs little in the file and much in memory."""
    named = b" ".join(b'a%d=""' % number for number in range(attributes))
    return with_parts(
        xlsx_file(["sku", "price"], ["mug", 5]),
        cellXfs=b"<xf/>" * formats,
        sheetData=(
            FORMULA
            + b"<row><c %b/>" % named
            + b"<c/>" * empty_cells
            + b"</row>"
        ),
    )


class TestAFileThatWouldFillTheMemory:
    """Small to upload, and each part unpacks to under the limit of all."""

    @pytest.fixture
    def held(self):
        """The most memory taken since it was last asked, in MB."""
        tracemalloc.start()
        now = 0

        def most() -> float:
            nonlocal now
            taken = tracemalloc.get_traced_memory()[1] - now
            tracemalloc.reset_peak()
            now = tracemalloc.get_traced_memory()[0]
            return taken / MB

        yield most
        tracemalloc.stop()

    @pytest.mark.parametrize(
        ("content", "why"),
        [
            (beside(formats=800_000), TOO_MUCH_BESIDE),
            (beside(formats=800_000, empty_cells=990_000), TOO_MUCH_BESIDE),
            (beside(empty_cells=990_000), TOO_MUCH_BESIDE),
            (beside(attributes=170_000), TOO_MUCH_BESIDE),
            (with_shared_strings(["ab"] * (61 * MB // 18)), TOO_LARGE),
            (
                b"sku;price;" + b"ab;" * (5 * MB // 3),
                "The file cannot be read.",
            ),
        ],
        ids=[
            "formats",
            "formats-and-empty-cells",
            "empty-cells",
            "attributes",
            "texts",
            "one-line-of-a-csv",
        ],
    )
    def test_it_is_refused(self, owner, mug, held, content, why):
        assert refusal(owner, content).startswith(why)
        assert held() < 150

    def test_too_many_texts(self, owner, mug, settings):
        settings.CATALOGUE_IMPORT_MAX_STRINGS = 10

        assert uploaded(owner, with_shared_strings(["mug"] * 10)).refusal == ""
        assert refusal(owner, with_shared_strings(["mug"] * 11)) == TOO_LARGE

    @pytest.mark.parametrize(
        ("element", "more"),
        [
            ("sheetData", b'<row r="%d" ht="15.75" customHeight="1"/>'),
            (
                "sheetData",
                (
                    b'<row r="%d"><c r="C1"><f t="shared" si="%d" ref="C1">'
                    b"A1+B1</f><v>1</v></c></row>"
                ),
            ),
            ("cols", b'<col min="1" max="%d" width="9" customWidth="1"/>'),
            ("mergeCells", b'<mergeCell ref="A%d:B9"/>'),
            ("hyperlinks", b'<hyperlink ref="A%d" location="b"/>'),
            (
                "conditionalFormatting",
                (
                    b'<cfRule type="expression" priority="%d"><formula>1'
                    b"</formula></cfRule>"
                ),
            ),
            (
                "dataValidations",
                (
                    b'<dataValidation type="list" sqref="A%d"><formula1>1'
                    b"</formula1></dataValidation>"
                ),
            ),
            ("rowBreaks", b'<brk id="%d" man="1"/>'),
            ("customSheetViews", b'<customSheetView guid="{%d}"/>'),
            ("extLst", b'<ext uri="{%d}"><a/></ext>'),
        ],
        ids=[
            "row-heights",
            "shared-formulas",
            "columns",
            "merged-cells",
            "links",
            "conditional-formats",
            "validations",
            "breaks",
            "views",
            "extensions",
        ],
    )
    def test_nothing_of_a_sheet_is_kept_but_the_row(
        self, tmp_path, settings, held, element, more
    ):
        settings.CATALOGUE_IMPORT_MAX_ROWS = 50_000
        count = range(4, 40_000)
        many = b"".join(
            more % ((number,) * more.count(b"%d")) for number in count
        )
        name = element.encode()
        at, all_of_it = (
            (element, many)
            if element == "sheetData"
            else ("worksheet", b"<%b>%b</%b>" % (name, many, name))
        )
        path = tmp_path / "upload"
        path.write_bytes(
            with_parts(
                xlsx_file(["sku", "price"], ["mug", 5]), **{at: all_of_it}
            )
        )
        held()

        with reading.opened(path) as table:
            first = next(table.rows)
            for _row in table.rows:
                pass

        assert first == (2, ["mug", 5])
        assert held() < 3

    def test_two_links_in_each_row_are_no_reason_to_refuse(
        self, owner, mug, settings
    ):
        settings.CATALOGUE_IMPORT_MAX_ROW_MARKS = 50
        links = b'<hyperlink ref="A2" location="b"/>' * 100
        content = with_parts(
            xlsx_file(["sku", "price"], ["mug", 5]),
            worksheet=b"<hyperlinks>" + links + b"</hyperlinks>",
        )

        assert uploaded(owner, content).to_update == 1

    def test_a_csv_is_read_line_by_line(self, tmp_path, held):
        """One emoji makes every letter of a text take four bytes."""
        path = tmp_path / "upload"
        lines = [
            "sku;name_el",
            "mug;😀",
            *(f"{n};{'a' * 990}" for n in range(5000)),
        ]
        path.write_text("\n".join(lines), encoding="utf-8")
        del lines
        held()

        with reading.opened(path) as table:
            assert sum(1 for _row in table.rows) == 5001

        assert held() < 3

    def test_long_texts_are_checked_fewer_at_a_time(self):
        rows = [(number, ["mug", "a" * 900_000]) for number in range(7)]

        assert [
            [number for number, _row in chunk]
            for chunk in imports._chunks(iter(rows))
        ] == [[0, 1, 2], [3, 4, 5], [6]]

    def test_what_nobody_thought_of_is_refused_too(self, owner, mug, settings):
        settings.CATALOGUE_IMPORT_MAX_MEMORY_BYTES = 20 * MB
        before = resource.getrlimit(resource.RLIMIT_AS)
        content = f'sku;name_el\nmug;"😀{"a" * 10 * MB}"\n'.encode()

        assert refusal(owner, content) == TOO_LARGE
        assert resource.getrlimit(resource.RLIMIT_AS) == before
        assert uploaded(owner, csv_file(["sku", "price"], ["mug", 5])).to_update

    def test_a_row_formatted_to_its_end_is_read(self, owner, mug):
        """Every column of Excel, as it writes one with a colour."""
        cells = b"".join(
            f'<c r="{get_column_letter(number)}4" s="0"/>'.encode()
            for number in range(1, 16_385)
        )
        content = with_parts(
            beside(), sheetData=b'<row r="5">' + cells + b"</row>"
        )

        assert uploaded(owner, content).refusal == ""

    def test_the_texts_of_a_large_one_are_read(self, owner, mug):
        cup = ProductFactory(sku="cup & saucer")
        content = with_shared_strings(["x", "cup &amp; saucer", *["ab"] * 9])

        this = uploaded(owner, content)

        assert this.refusal == ""
        assert [row.product_id for row in rows_of(this)] == [mug.pk, cup.pk]

    @pytest.mark.parametrize(
        "part",
        [
            "xl/worksheets/sheet1.xml",
            "xl/sharedStrings.xml",
            "xl/styles.xml",
            "xl/workbook.xml",
            "xl/_rels/workbook.xml.rels",
            "[Content_Types].xml",
        ],
    )
    @pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
    def test_a_part_with_a_dtd_is_refused(self, owner, mug, part, encoding):
        """It can add to each cell what the file does not have."""
        out = io.BytesIO()
        with (
            zipfile.ZipFile(io.BytesIO(with_shared_strings(["x", "y"]))) as old,
            zipfile.ZipFile(out, "w") as new,
        ):
            assert part in old.namelist()
            for name in old.namelist():
                data = old.read(name)
                if name == part:
                    text = re.sub(r"^<\?xml.*?\?>", "", data.decode()).lstrip()
                    data = (
                        f'<?xml version="1.0" encoding="{encoding}"?>'
                        '<!DOCTYPE a [<!ATTLIST c x CDATA "y">]>'
                        f"{text}"
                    ).encode(encoding)
                new.writestr(name, data)

        assert refusal(owner, out.getvalue()).startswith(
            "The file cannot be read."
        )

    def test_a_picture_can_be_large(self, owner, mug, settings):
        settings.CATALOGUE_IMPORT_MAX_PART_BYTES = 50_000
        content = io.BytesIO(xlsx_file(["sku", "price"], ["mug", 5]))
        with zipfile.ZipFile(content, "a") as archive:
            archive.writestr("xl/media/image1.png", b"0" * 60_000)

        assert uploaded(owner, content.getvalue()).to_update == 1

    def test_many_rows_are_not_one(self, owner, mug, settings):
        settings.CATALOGUE_IMPORT_MAX_ROW_BYTES = 30_000
        rows = [[f"no{number}", number] for number in range(3000)]

        this = uploaded(owner, xlsx_file(["sku", "price"], *rows))

        assert (this.refusal, this.rows_total) == ("", 3000)


class TestTheColumnsOfAFile:
    LIMIT = "The file has more than 200 columns."

    def test_blank_lines_above_the_headings(self, owner, mug):
        this = uploaded(owner, b"\n , \nsku,price\nmug,12.50\n")

        [row] = rows_of(this)
        assert (row.number, row.changes) == (4, {"price": ["10", "12.5"]})

    @pytest.mark.parametrize("column", [201, 202, 203, 5000])
    def test_one_past_the_last_is_not_dropped(self, owner, mug, column):
        workbook = Workbook()
        workbook.active.append(["sku", "price"])
        workbook.active.append(["mug", 5])
        workbook.active.cell(row=1, column=column, value="name_en")

        assert refusal(owner, saved(workbook)) == self.LIMIT

    @pytest.mark.parametrize("column", [3, 202, 203, 5000])
    def test_a_cell_past_the_headings_is_told(self, owner, mug, column):
        workbook = Workbook()
        workbook.active.append(["sku", "price"])
        workbook.active.append(["mug", 5])
        workbook.active.cell(row=2, column=column, value="lost")
        workbook.active.cell(row=2, column=column + 1, value=" ")

        [row] = rows_of(uploaded(owner, saved(workbook)))

        assert row.action == "ERROR"
        assert row.problems[0]["text"].startswith("The row has more cells")

    def test_the_rows_with_errors_of_the_widest_file(self, owner, mug):
        """The column that says what is wrong is ours, not one of the 200."""
        others = [f"own {number}" for number in range(198)]
        content = xlsx_file(
            ["sku", "price", *others], ["nope", 5, *["x"] * 198]
        )
        this = uploaded(owner, content)
        with this.report.open("rb") as file:
            report = file.read()

        again = uploaded(owner, report)

        assert (again.refusal, again.rows_total) == ("", 1)
        one_more = xlsx_file(["problem", "sku", "price", *others, "one more"])
        assert refusal(owner, one_more) == self.LIMIT


def test_two_rows_with_one_number(owner, mug):
    """Which of the two is meant is not for us to say."""
    content = with_parts(
        xlsx_file(["sku", "price"], ["mug", 1]),
        sheetData=b'<row r="2"><c r="B2"><v>2</v></c></row>',
    )

    assert refusal(owner, content).startswith("The file cannot be read.")


def test_a_row_far_below_the_last_is_not_read_for_ever(owner, mug):
    content = io.BytesIO(xlsx_file(["sku", "price"], ["mug", 1]))
    out = io.BytesIO()
    with zipfile.ZipFile(content) as old, zipfile.ZipFile(out, "w") as new:
        for part in old.namelist():
            data = old.read(part)
            if part.startswith("xl/worksheets/"):
                data = data.replace(
                    b"</sheetData>",
                    b'<row r="99999999"><c r="A99999999"><v>1</v></c></row>'
                    b"</sheetData>",
                )
            new.writestr(part, data)

    assert uploaded(owner, out.getvalue()).rows_total == 1


class TestFormulas:
    def file(self, cell: str, encoding: str = "utf-8") -> bytes:
        """An XLSX whose price is the raw XML *cell*."""
        workbook = Workbook()
        workbook.active.append(["sku", "price", "name_el"])
        workbook.active.append(["mug", 987, "x"])
        content, out = io.BytesIO(saved(workbook)), io.BytesIO()
        with zipfile.ZipFile(content) as old, zipfile.ZipFile(out, "w") as new:
            for part in old.namelist():
                data = old.read(part)
                if part.startswith("xl/worksheets/"):
                    assert b'<c r="B2" t="n"><v>987</v></c>' in data
                    data = data.replace(
                        b'<c r="B2" t="n"><v>987</v></c>', cell.encode()
                    )
                    data = (
                        f'<?xml version="1.0" encoding="{encoding}"?>'
                        f"{data.decode()}"
                    ).encode(encoding)
                new.writestr(part, data)
        return out.getvalue()

    def test_its_result_is_read(self, owner, mug):
        content = self.file('<c r="B2"><f>A1*2</f><v>12.5</v></c>')

        [row] = rows_of(uploaded(owner, content))

        assert row.changes["price"] == ["10", "12.5"]

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
    def test_without_a_result_it_is_an_error_not_an_empty_cell(
        self, owner, mug, encoding
    ):
        content = self.file('<c r="B2"><f>A1</f></c>', encoding)

        [row] = rows_of(uploaded(owner, content))

        [problem] = row.problems
        assert row.action == "ERROR"
        assert problem["column"] == "price"
        assert problem["text"].startswith("The cell has a formula without")

    def test_an_empty_text_as_its_result_is_an_empty_cell(self, owner, mug):
        content = self.file('<c r="B2" t="str"><f>IF(1,"")</f><v></v></c>')

        [row] = rows_of(uploaded(owner, content))

        assert (row.problems, "price" in row.changes) == ([], False)


class TestNotices:
    def texts(self, this: CatalogueImport) -> list[tuple[str, bool]]:
        return [(each["text"], each["serious"]) for each in this.notices]

    def test_a_file_of_another_store(self, owner, mug):
        content = xlsx_file(
            ["sku", "price"],
            ["mug", 5],
            contract_version=1,
            store="another",
            store_name="Άλλο κατάστημα",
        )

        [(text, serious)] = self.texts(uploaded(owner, content))

        assert text.startswith(
            "This file was exported from another store, Άλλο κατάστημα."
        )
        assert serious is True

    def test_empty_rows_after_what_we_wrote_about_the_file(self, owner, mug):
        """Google Sheets saves every sheet with a thousand rows."""
        content = with_parts(
            xlsx_file(
                ["sku", "price"],
                ["mug", 5],
                contract_version=1,
                store="another",
            ),
            sheetData=b"".join(b'<row r="%d"/>' % n for n in range(3, 1001)),
        )

        this = uploaded(owner, content)

        assert (this.refusal, this.to_update) == ("", 1)
        [(text, _serious)] = self.texts(this)
        assert text.startswith("This file was exported from another store")

    def test_the_first_of_many_sheets(self, owner, mug):
        workbook = Workbook()
        workbook.active.title = "Μάιος"
        workbook.active.append(["sku", "price"])
        workbook.active.append(["mug", 5])
        workbook.create_sheet("Ιούνιος")

        assert self.texts(uploaded(owner, saved(workbook))) == [
            (
                (
                    "The file has more than one sheet. Only the first is read: "
                    "Μάιος."
                ),
                False,
            )
        ]

    def test_an_encoding_that_was_guessed(self, owner, mug):
        rows = ["sku", "name_el"], ["mug", "Ποτήρι"]

        [(text, serious)] = self.texts(
            uploaded(owner, csv_file(*rows, encoding="cp1253"))
        )

        assert text.startswith("The file does not say how its letters are")
        assert serious is False
        assert self.texts(uploaded(owner, csv_file(*rows))) == []

    def test_columns_nobody_knows(self, owner, mug):
        this = uploaded(
            owner,
            csv_file(["sku", "price", "Κωδ.", "images"], ["mug", 5, 1, 2]),
        )

        assert self.texts(this) == [
            ("Not imported yet: images.", False),
            ('Columns that are not known: "κωδ.".', False),
        ]

    def test_the_same_file_again(self, owner, mug):
        content = csv_file(["sku", "price"], ["mug", 5])
        first = uploaded(owner, content)
        assert self.texts(uploaded(owner, content)) == []

        CatalogueImport.objects.filter(pk=first.pk).update(
            applied_at=timezone.now() - timedelta(days=6)
        )
        assert self.texts(uploaded(owner, content)) == [
            (f"The same file was applied already, as {first.job}.", True)
        ]
        CatalogueImport.objects.filter(pk=first.pk).update(
            applied_at=timezone.now() - timedelta(days=8)
        )
        assert self.texts(uploaded(owner, content)) == []
