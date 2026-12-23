"""The files staff export: text stays text in every cell of the CSV, whatever
list separator the program that reads it uses, and the XML parses."""

from __future__ import annotations

import csv
import io
import random
import re
from xml.etree import ElementTree

import pytest
from django.contrib.admin import AdminSite
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory
from django.utils import translation

from admin.export import csv_cell
from contact.admin import ContactAdmin
from contact.factories import ContactFactory
from contact.models import Contact
from loyalty.admin import PointsTransactionAdmin
from loyalty.enum import TransactionType
from loyalty.models.transaction import PointsTransaction
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


def _request():
    request = RequestFactory().get("/admin/")
    request.user = UserAccountFactory(is_staff=True, is_superuser=True)
    request.session = {}
    request._messages = FallbackStorage(request)
    return request


def _export():
    return ContactAdmin(Contact, AdminSite()).export_csv(
        _request(), Contact.objects.all()
    )


def _formulas(text, delimiter):
    """The cells that start a formula when *text* is read with *delimiter*."""
    return [
        cell
        for row in csv.reader(
            io.StringIO(text, newline=""), delimiter=delimiter
        )
        for cell in row
        if re.match(r"\s*[=+\-@＝＋－＠]", cell)
    ]


@pytest.mark.parametrize("delimiter", [",", ";"])
def test_text_stays_text_in_every_cell(delimiter):
    ContactFactory(
        name="=1+1", message='one;=1+1\n@two\t-three\r+four;"=1+1"\n\n =5'
    )

    text = _export().content.decode()

    assert "=1+1" in text
    assert _formulas(text, delimiter) == []


@pytest.mark.parametrize("delimiter", [",", ";"])
def test_no_mix_of_separators_quotes_and_signs_starts_a_formula(delimiter):
    draw = random.Random(1221)
    for _ in range(5000):
        values = [
            "".join(draw.choices('=+-@＝;,\t\r\n" a1', k=draw.randint(0, 9)))
            for _ in range(3)
        ]
        out = io.StringIO(newline="")
        writer = csv.writer(out, quoting=csv.QUOTE_ALL)
        writer.writerow(["id", *map(csv_cell, values)])

        numbers = [v for v in values if re.fullmatch(r"[+-]1+( 1+)*", v)]
        found = _formulas(out.getvalue(), delimiter)
        assert set(found) <= set(numbers), values


@pytest.mark.parametrize(
    ("value", "cell"),
    [
        ("=1+1", "'=1+1"),
        ("one;=1+1", "one;'=1+1"),
        ("one\n-two", "one\n'-two"),
        ("-12.50", "-12.50"),
        ("+306912345678", "+306912345678"),
        ("+30 210 1234567", "+30 210 1234567"),
        ("a=b; c - d", "a=b; c - d"),
        ("one\n\ntwo;", "one\n\ntwo;"),
        ("", ""),
    ],
)
def test_only_the_start_of_a_cell_is_marked(value, cell):
    assert csv_cell(value) == cell


def test_a_greek_file_name_is_encoded_for_the_header():
    with translation.override("el"):
        response = _export()

    assert response["Content-Disposition"].startswith(
        "attachment; filename*=utf-8''"
    )


@pytest.mark.parametrize("language", ["el", "en"])
def test_the_xml_parses_where_the_model_has_a_name_of_two_words(language):
    row = PointsTransaction.objects.create(
        user=UserAccountFactory(),
        points=5,
        transaction_type=TransactionType.EARN,
    )

    with translation.override(language):
        response = PointsTransactionAdmin(
            PointsTransaction, AdminSite()
        ).export_xml(_request(), PointsTransaction.objects.all())

    root = ElementTree.fromstring(response.content)
    assert [(e.tag, e.findtext("id")) for e in root] == [
        ("pointstransaction", str(row.pk))
    ]
