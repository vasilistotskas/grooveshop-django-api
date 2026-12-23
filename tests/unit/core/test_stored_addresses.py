"""Every address is stored the same way (``normalise_address``), so that a
stored row and an account's lower-cased address agree on ``same_mailbox``.
"""

from __future__ import annotations

import pytest
from django.apps import apps
from django.db import models
from django.db.models.signals import pre_save
from django.forms import modelform_factory

from product.factories.product import ProductFactory
from product.models.alert import ProductAlert, ProductAlertKind
from user.factories.account import UserAccountFactory
from user.forms import UserAccountCreationForm
from user.models import UserAccount
from user.models.subscription import SubscriptionTopic, UserSubscription

TYPED = "Name@Éxample.GR"
STORED = "Name@éxample.gr"

_EMAIL_FIELDS = [
    pytest.param(model, field.attname, id=f"{model._meta.label}.{field.name}")
    for model in apps.get_models()
    for field in model._meta.concrete_fields
    if isinstance(field, models.EmailField)
]


@pytest.mark.parametrize(("model", "attname"), _EMAIL_FIELDS)
def test_every_email_column_is_written_in_one_form(model, attname):
    instance = model()
    setattr(instance, attname, TYPED)

    pre_save.send(
        sender=model,
        instance=instance,
        raw=False,
        using="default",
        update_fields=None,
    )

    assert getattr(instance, attname) == STORED


@pytest.mark.django_db
class TestTakenAddressInAForm:
    def test_the_admin_add_form_refuses_an_account_that_exists(self):
        UserAccountFactory(email=STORED)

        form = UserAccountCreationForm(
            data={
                "email": TYPED,
                "password1": "a-long-Passw0rd!",
                "password2": "a-long-Passw0rd!",
            }
        )

        assert not form.is_valid()
        assert "email" in form.errors

    def test_the_admin_change_form_refuses_an_account_that_exists(self):
        UserAccountFactory(email=STORED)
        other = UserAccountFactory(email="other@example.com")
        form_class = modelform_factory(UserAccount, fields=["email"])

        form = form_class(data={"email": TYPED}, instance=other)

        assert not form.is_valid()
        assert "email" in form.errors


@pytest.mark.django_db
class TestSavedRows:
    def test_a_guest_alert_is_stored_and_found_in_that_form(self):
        alert = ProductAlert.objects.create(
            kind=ProductAlertKind.RESTOCK,
            product=ProductFactory(),
            email=TYPED,
        )

        alert.refresh_from_db()
        assert alert.email == STORED
        assert list(
            ProductAlert.objects.filter(email__same_mailbox="name@éxample.gr")
        ) == [alert]

    def test_a_save_that_names_the_address_writes_that_form(self):
        user = UserAccountFactory(email="name@example.com")
        user.email = TYPED

        user.save(update_fields=["email"])

        user.refresh_from_db()
        assert user.email == STORED

    def test_a_deferred_address_is_left_alone(self, django_assert_num_queries):
        topic = SubscriptionTopic.objects.create(slug="t", name="T")
        row = UserSubscription.objects.create(topic=topic, email=TYPED)
        loaded = UserSubscription.objects.only("pk", "status").get(pk=row.pk)

        with django_assert_num_queries(0):
            pre_save.send(
                sender=UserSubscription,
                instance=loaded,
                raw=False,
                using="default",
                update_fields=["status"],
            )

        assert "email" not in loaded.__dict__
