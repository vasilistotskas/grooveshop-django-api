"""The Data Manager request body of a paid order, field by field.

Names and values are the API's (``google_ads_dm.services`` cites the pages).
"""

from __future__ import annotations

import copy
import hashlib

import pytest

from google_ads_dm.services import (
    build_purchase_body,
    hash_identifier,
    loggable_body,
    normalise_email,
)
from tests.unit.google_ads_dm.conftest import (
    ACTION_ID,
    CUSTOMER_ID,
    GCLID,
    MANAGER_ID,
    PAID_AT_MICROS,
    ads_context,
    ads_order,
    store_stand_in,
)

pytestmark = pytest.mark.django_db

EMAIL_HASH = hashlib.sha256(b"maria@example.com").hexdigest()
PHONE_HASH = hashlib.sha256(b"+306912345678").hexdigest()


def _body(order, context):
    return build_purchase_body(
        order, context, purchased_at_micros=PAID_AT_MICROS
    )


class TestTheBody:
    def test_the_whole_body_with_a_click_id_and_consent(self, bind_tenant):
        bind_tenant(store_stand_in())
        order = ads_order()

        body = _body(order, ads_context())

        assert body == {
            "destinations": [
                {
                    "operatingAccount": {
                        "accountType": "GOOGLE_ADS",
                        "accountId": CUSTOMER_ID,
                    },
                    "productDestinationId": ACTION_ID,
                }
            ],
            "consent": {
                "adUserData": "CONSENT_GRANTED",
                "adPersonalization": "CONSENT_DENIED",
            },
            "encoding": "HEX",
            "events": [
                {
                    "eventTimestamp": "2025-12-14T16:33:20+00:00",
                    "transactionId": str(order.pk),
                    "conversionValue": 49.9,
                    "currency": "EUR",
                    "eventSource": "WEB",
                    "adIdentifiers": {"gclid": GCLID},
                    "userData": {
                        "userIdentifiers": [
                            {"emailAddress": EMAIL_HASH},
                            {"phoneNumber": PHONE_HASH},
                        ]
                    },
                }
            ],
        }

    def test_a_manager_account_is_the_login_account(self, bind_tenant):
        bind_tenant(store_stand_in(google_ads_login_customer_id=MANAGER_ID))

        body = _body(ads_order(), ads_context())

        assert body["destinations"] == [
            {
                "operatingAccount": {
                    "accountType": "GOOGLE_ADS",
                    "accountId": CUSTOMER_ID,
                },
                "loginAccount": {
                    "accountType": "GOOGLE_ADS",
                    "accountId": MANAGER_ID,
                },
                "productDestinationId": ACTION_ID,
            }
        ]

    def test_the_transaction_id_is_the_id_the_browser_tag_sends(
        self, bind_tenant
    ):
        # useCheckoutSuccess: ``String(order.value.id)``
        bind_tenant(store_stand_in())
        order = ads_order()

        event = _body(order, ads_context())["events"][0]

        assert event["transactionId"] == str(order.id)


class TestTheShoppersData:
    def test_without_ad_user_data_no_email_or_phone_is_sent(self, bind_tenant):
        bind_tenant(store_stand_in())
        order = ads_order()

        body = _body(order, ads_context(ad_user_data=False))

        assert "userData" not in body["events"][0]
        assert body["events"][0]["adIdentifiers"] == {"gclid": GCLID}
        assert body["consent"]["adUserData"] == "CONSENT_DENIED"

    def test_an_order_without_a_click_is_matched_by_the_hash_alone(
        self, bind_tenant
    ):
        bind_tenant(store_stand_in())
        context = ads_context()
        del context["gclid"]

        event = _body(ads_order(), context)["events"][0]

        assert "adIdentifiers" not in event
        assert event["userData"]["userIdentifiers"] == [
            {"emailAddress": EMAIL_HASH},
            {"phoneNumber": PHONE_HASH},
        ]

    @pytest.mark.parametrize("kind", ["gbraid", "wbraid"])
    def test_the_other_click_ids_go_as_they_are(self, bind_tenant, kind):
        bind_tenant(store_stand_in())
        context = ads_context()
        del context["gclid"]
        context[kind] = "abc_DEF-123"

        event = _body(ads_order(), context)["events"][0]

        assert event["adIdentifiers"] == {kind: "abc_DEF-123"}

    @pytest.mark.parametrize(
        ("include_gclid", "expected"),
        [
            (True, {"gclid": GCLID}),
            (False, {"gbraid": "g"}),
        ],
        ids=["all three", "gbraid and wbraid"],
    )
    def test_one_click_id_is_sent_the_first_of_gclid_gbraid_wbraid(
        self, bind_tenant, include_gclid, expected
    ):
        bind_tenant(store_stand_in())
        context = ads_context(wbraid="w", gbraid="g")
        if not include_gclid:
            del context["gclid"]

        event = _body(ads_order(), context)["events"][0]

        assert event["adIdentifiers"] == expected


class TestNormalisation:
    @pytest.mark.parametrize(
        ("email", "normalised"),
        [
            ("Maria@Example.com", "maria@example.com"),
            ("  maria@example.com\n", "maria@example.com"),
            ("ma ria@example.com", "maria@example.com"),
            # Other domains keep their dots and plus signs.
            ("Maria.P+shop@example.com", "maria.p+shop@example.com"),
            ("Jane.Doe@gmail.com", "janedoe@gmail.com"),
            ("jane.doe+shop@googlemail.com", "janedoe@googlemail.com"),
            ("jane.doe+a+b@gmail.com", "janedoe@gmail.com"),
            # Only the local part loses its dots.
            ("jane@mail.gmail.com", "jane@mail.gmail.com"),
            ("a.b@my.gmail.com", "a.b@my.gmail.com"),
        ],
    )
    def test_email(self, email, normalised):
        assert normalise_email(email) == normalised

    def test_the_hash_is_sha256_in_hex(self):
        assert hash_identifier("maria@example.com") == EMAIL_HASH
        assert len(EMAIL_HASH) == 64

    def test_the_phone_is_hashed_in_e164_with_its_plus(self, bind_tenant):
        bind_tenant(store_stand_in())
        order = ads_order(phone="+30 691 234 5678")

        identifiers = _body(order, ads_context())["events"][0]["userData"][
            "userIdentifiers"
        ]

        assert identifiers == [
            {"emailAddress": EMAIL_HASH},
            {"phoneNumber": PHONE_HASH},
        ]


class TestWhatIsLogged:
    def test_the_log_keeps_the_body_without_the_personal_parts(
        self, bind_tenant
    ):
        bind_tenant(store_stand_in())
        body = _body(ads_order(), ads_context())
        before = copy.deepcopy(body)

        logged = loggable_body(body)

        event = logged["events"][0]
        assert set(event) == {
            "eventTimestamp",
            "transactionId",
            "conversionValue",
            "currency",
            "eventSource",
        }
        assert logged["destinations"] == body["destinations"]
        assert logged["consent"] == body["consent"]
        text = str(logged)
        for personal in (GCLID, EMAIL_HASH, PHONE_HASH):
            assert personal not in text
        # The body itself is untouched.
        assert body == before
        assert "adIdentifiers" in body["events"][0]
        assert "userData" in body["events"][0]
