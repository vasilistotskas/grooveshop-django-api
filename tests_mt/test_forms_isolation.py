"""A form's answer stays in the store it was sent to, and is checked against
that store's own pages: a page of the same key, version and form elsewhere is
another store's."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from django_tenants.utils import tenant_context
from extra_settings.models import Setting
from rest_framework.exceptions import ValidationError

from builder.factories import (
    BuilderDocumentFactory,
    BuilderReleaseFactory,
    BuilderVersionFactory,
)
from builder.models import BuilderDocument, BuilderRelease
from forms.answering import Submission, take
from forms.errors import FormNotFound
from forms.factories import FormAnswerFactory
from forms.models import FormAnswer
from forms.tasks import purge_expired_form_answers
from tests.utils.builder_forms import form, form_page, node

pytestmark = pytest.mark.django_db

PAGE = "page:quote"


@pytest.fixture
def two_stores(mt_tenant, mt_tenant_b):
    yield mt_tenant, mt_tenant_b

    for tenant in (mt_tenant, mt_tenant_b):
        with tenant_context(tenant):
            FormAnswer.objects.all().delete()
            BuilderRelease.objects.filter(versions__has_key=PAGE).delete()
            BuilderDocument.objects.filter(key=PAGE).delete()


def _release(tenant, *, field: str, label: str) -> None:
    with tenant_context(tenant):
        version = BuilderVersionFactory(
            document=BuilderDocumentFactory(key=PAGE),
            data=form_page(form({field: node("input", label=label)})),
        )
        last = BuilderRelease.objects.order_by("-number").first()
        BuilderReleaseFactory(
            number=last.number + 1 if last else 1, versions={PAGE: version.pk}
        )


def _sent(answer_id: uuid.UUID, **values: str) -> Submission:
    return Submission(
        answer_id=answer_id,
        document=PAGE,
        version=1,
        form="form_1",
        locale="el",
        path="/quote",
        values=values,
        trapped=False,
    )


def _labels(tenant) -> list[str]:
    with tenant_context(tenant):
        return [
            each["label"]
            for answer in FormAnswer.objects.all()
            for each in answer.answers
        ]


def test_an_answer_is_kept_and_checked_in_its_own_store(two_stores):
    first, second = two_stores
    _release(first, field="roof", label="Roof")
    _release(second, field="boat", label="Boat")
    same_id = uuid.uuid4()

    with tenant_context(first):
        take(_sent(same_id, roof="tiles"), None)
        with pytest.raises(ValidationError):
            take(_sent(uuid.uuid4(), boat="blue"), None)
    # The other store has seen no answer of this id.
    with tenant_context(second):
        take(_sent(same_id, boat="blue"), None)

    assert _labels(first) == ["Roof"]
    assert _labels(second) == ["Boat"]


def test_a_store_without_the_page_has_no_such_form(two_stores):
    first, second = two_stores
    _release(first, field="roof", label="Roof")

    with tenant_context(second), pytest.raises(FormNotFound):
        take(_sent(uuid.uuid4(), roof="tiles"), None)

    assert _labels(second) == []


def test_one_stores_limit_is_not_anothers(two_stores, settings):
    settings.FORM_ANSWERS_MAX_KEPT = 1
    first, second = two_stores
    _release(first, field="roof", label="Roof")
    _release(second, field="roof", label="Roof")

    for tenant in (first, second):
        with tenant_context(tenant):
            take(_sent(uuid.uuid4(), roof="tiles"), None)

    assert (_labels(first), _labels(second)) == (["Roof"], ["Roof"])


def test_one_stores_period_deletes_only_its_own_answers(two_stores):
    short, long = two_stores
    for tenant, days in ((short, 30), (long, 365)):
        with tenant_context(tenant):
            Setting.objects.update_or_create(
                name="FORM_ANSWERS_RETENTION_DAYS",
                defaults={"value_type": Setting.TYPE_INT, "value_int": days},
            )
            FormAnswerFactory()
            FormAnswer.objects.update(
                created_at=timezone.now() - timedelta(days=90)
            )

    # ``.run`` is the task's body, in the schema bound here.
    with tenant_context(short):
        assert purge_expired_form_answers.run() == 1

    assert _labels(short) == []
    assert _labels(long) == ["Your name", "Email"]
