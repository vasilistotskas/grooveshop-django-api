"""The files staff export: what a shopper typed, in the CSV they open in a
spreadsheet, and an XML that parses."""

from __future__ import annotations

import csv
import io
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


def test_text_a_spreadsheet_would_run_is_exported_as_text():
    ContactFactory(name="@SUM(1)", message='=HYPERLINK("http://x.example";"a")')

    [_header, cells] = csv.reader(io.StringIO(_export().content.decode()))

    assert "'@SUM(1)" in cells
    assert '\'=HYPERLINK("http://x.example";"a")' in cells


@pytest.mark.parametrize("value", ["-12.50", "+306912345678", "a=b", ""])
def test_a_signed_number_and_plain_text_stay_as_they_are(value):
    assert csv_cell(value) == value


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
