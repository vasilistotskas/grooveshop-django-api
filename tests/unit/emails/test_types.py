"""The rules a single email type must satisfy to exist."""

from __future__ import annotations

import pytest
from django.core.exceptions import ImproperlyConfigured

from emails.types import Audience, Kind, MarketingBasis, Owner
from tests.utils.emails import probe


class TestKey:
    @pytest.mark.parametrize(
        "key", ["order.shipped", "team.new_order", "newsletter", "a1.b2.c3"]
    )
    def test_accepts_lowercase_words_joined_by_dots(self, key):
        assert probe(key).key == key

    @pytest.mark.parametrize(
        "key",
        [
            "Order.shipped",
            "order shipped",
            "order-shipped",
            "order..shipped",
            ".order",
            "order.",
            "παραγγελία",
            "",
            "a" * 65,
        ],
    )
    def test_refuses_anything_else(self, key):
        with pytest.raises(ImproperlyConfigured, match="key"):
            probe(key)

    def test_the_longest_key_the_tables_hold_is_accepted(self):
        assert probe("a" * 64).key == "a" * 64


class TestInvariants:
    def test_marketing_mail_cannot_be_required(self):
        with pytest.raises(ImproperlyConfigured, match="marketing"):
            probe(kind=Kind.MARKETING, required=True)

    def test_marketing_mail_states_its_basis(self):
        with pytest.raises(
            ImproperlyConfigured, match="marketing mail states its basis"
        ):
            probe(kind=Kind.MARKETING, basis=None)

    def test_only_marketing_mail_has_a_basis(self):
        with pytest.raises(
            ImproperlyConfigured, match="only marketing mail has a basis"
        ):
            probe(kind=Kind.TRANSACTIONAL, basis=MarketingBasis.CONSENT)

    @pytest.mark.parametrize(
        "fields",
        [{"kind": Kind.MARKETING}, {"audience": Audience.STORE_STAFF}],
        ids=["marketing", "staff"],
    )
    def test_only_other_mail_to_customers_unsubscribes_from_a_type(
        self, fields
    ):
        with pytest.raises(ImproperlyConfigured, match="unsubscribe opts out"):
            probe(unsubscribes_from="cart.checkout_abandoned", **fields)

    def test_a_platform_type_cannot_be_sent_to_customers(self):
        with pytest.raises(ImproperlyConfigured, match="platform"):
            probe(owner=Owner.PLATFORM, audience=Audience.CUSTOMER)

    @pytest.mark.parametrize(
        "audience", [Audience.STORE_STAFF, Audience.PLATFORM_OPERATOR]
    )
    def test_a_platform_type_may_write_to_staff_and_operators(self, audience):
        assert probe(owner=Owner.PLATFORM, audience=audience)

    @pytest.mark.parametrize(
        ("owner", "audience"),
        [
            (Owner.STORE, Audience.CUSTOMER),
            (Owner.PLATFORM, Audience.STORE_STAFF),
            (Owner.PLATFORM, Audience.PLATFORM_OPERATOR),
        ],
    )
    def test_only_a_stores_mail_to_its_staff_goes_to_its_inboxes(
        self, owner, audience
    ):
        with pytest.raises(
            ImproperlyConfigured,
            match="only a store's mail to its own staff goes to its inboxes",
        ):
            probe(owner=owner, audience=audience, to_store_inboxes=True)

    def test_a_stores_mail_to_its_staff_may_go_to_its_inboxes(self):
        email_type = probe(
            owner=Owner.STORE,
            audience=Audience.STORE_STAFF,
            to_store_inboxes=True,
        )

        assert email_type.to_store_inboxes is True

    def test_every_broken_rule_is_named_at_once(self):
        with pytest.raises(ImproperlyConfigured) as raised:
            probe("Bad Key", kind=Kind.MARKETING, required=True)

        assert "key" in str(raised.value)
        assert "marketing" in str(raised.value)


class TestSubject:
    @pytest.mark.parametrize(
        "subject",
        [
            "{order.user.password}",
            "{order.__class__}",
            "{items[0]}",
            "{0}",
            "{}",
            "{x!r}",
            "{x:>10}",
            "{unclosed",
        ],
    )
    def test_only_plain_named_fields_are_accepted(self, subject):
        with pytest.raises(ImproperlyConfigured, match="subject"):
            probe(subject=subject)

    def test_plain_fields_and_escaped_braces_are_accepted(self):
        assert probe(subject="Order #{order_id} {{raw}}")


class TestDerivedValues:
    def test_the_list_id_is_the_key_with_dashes(self):
        assert probe("order.payment_failed").list_id == "order-payment_failed"

    def test_a_stated_list_id_is_kept(self):
        assert probe(
            "order.received", list_id="order_confirmation"
        ).list_id == ("order_confirmation")

    def test_only_a_required_type_is_not_switchable(self):
        assert probe(required=False).switchable is True
        assert probe(required=True).switchable is False

    def test_only_marketing_takes_an_opt_out(self):
        assert probe(kind=Kind.MARKETING).opt_out_applies is True
        assert probe(kind=Kind.TRANSACTIONAL).opt_out_applies is False
