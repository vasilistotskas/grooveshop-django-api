"""A button that copies an offer's code names the offer, never a code.

So what decides whether a page may hold it is the offer: only one whose code
any shopper may be told goes on a page.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone
from djmoney.money import Money

from builder import scheduling
from builder.errors import DocumentInvalid
from builder.models import BuilderReference, ReferenceKind, ScheduleStatus
from builder.services import drafts, publishing
from promotion.enum import PromotionTrigger
from promotion.factories import PromotionCodeFactory, PromotionFactory
from promotion.models import PromotionRedemption
from tests.utils.builder import document, reviewed_now, section
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

HOME = "template:home"
POINTER = "/sections/a/settings/act/promotion"


@pytest.fixture(autouse=True)
def buttons(catalogue, features_on):
    """The hero block also holds an action, as the storefront's button does."""
    hero = next(b for b in catalogue.blocks if b["type"] == "hero")
    hero["schema"]["properties"]["act"] = {"type": "object"}
    hero["data"] = {
        "/act/promotion": {
            "field": "ref",
            "kind": "promotion",
            "onMissing": "empty",
        }
    }
    catalogue.data_limits = {
        "maxPickedIds": 24,
        "maxFilterIds": 5,
        "maxQueriesPerDocument": 12,
        "maxQueryLimit": 24,
    }


def save(admin, promotion_id, revision=0):
    act = {"kind": "copyCode", "promotion": promotion_id}
    return drafts.save_draft(
        admin,
        key=HOME,
        draft=document(("a", section("hero@2", {"title": "x", "act": act}))),
        i18n={},
        expected_revision=revision,
    )


def publish(admin):
    return publishing.publish(admin, keys=[HOME], reviewed=reviewed_now(HOME))


def offer(*codes: dict, **fields) -> int:
    promotion = PromotionFactory(**fields)
    for code in codes:
        PromotionCodeFactory(promotion=promotion, **code)
    return promotion.pk


def personal() -> int:
    return offer({"assigned_to": UserAccountFactory()})


def of_a_deleted_account() -> int:
    owner = UserAccountFactory()
    pk = offer({"assigned_to": owner})
    owner.delete()
    return pk


def used_up() -> int:
    pk = offer({}, usage_limit_total=1)
    PromotionRedemption.objects.create(promotion_id=pk, amount=Money(1, "EUR"))
    return pk


def code_used_up() -> int:
    promotion = PromotionFactory()
    code = PromotionCodeFactory(promotion=promotion, usage_limit=2)
    for _ in range(2):
        PromotionRedemption.objects.create(
            promotion=promotion, code=code, amount=Money(1, "EUR")
        )
    return promotion.pk


def deleted() -> int:
    promotion = PromotionFactory()
    pk = promotion.pk
    promotion.delete()
    return pk


NOT_FOR_A_PAGE = {
    "a customer's own code": personal,
    "a guest's own code": lambda: offer({"assigned_to_email": "a@b.test"}),
    "the code of a deleted account": of_a_deleted_account,
    "a single-use code": lambda: offer({"usage_limit": 1}),
    "a code switched off": lambda: offer({"is_active": False}),
    "no code": offer,
    "automatic, with a code left over": lambda: offer(
        {}, trigger=PromotionTrigger.AUTOMATIC
    ),
    "switched off": lambda: offer({}, is_active=False),
    "ended": lambda: offer({}, ends_at=timezone.now() - timedelta(minutes=1)),
    "not started": lambda: offer(
        {}, starts_at=timezone.now() + timedelta(hours=1)
    ),
    "used up": used_up,
    "code used up": code_used_up,
    "deleted": deleted,
}


def test_an_offer_with_a_public_code_is_published_and_indexed(admin):
    pk = offer({}, {"assigned_to_email": "vip@example.test"})
    save(admin, pk)

    publish(admin)

    assert list(
        BuilderReference.objects.values_list(
            "kind", "target", "document", "node_path"
        )
    ) == [(ReferenceKind.PROMOTION, str(pk), HOME, POINTER)]


@pytest.mark.parametrize("make", NOT_FOR_A_PAGE.values(), ids=NOT_FOR_A_PAGE)
def test_an_offer_a_page_may_not_name_is_refused(admin, make):
    pk = make()
    save(admin, pk)

    with pytest.raises(DocumentInvalid) as caught:
        publish(admin)

    assert [
        (issue.path, issue.code, issue.params) for issue in caught.value.issues
    ] == [
        (
            POINTER,
            "reference_not_found",
            {"kind": "promotion", "target": str(pk)},
        )
    ]


@pytest.mark.parametrize("typed", ["SUMMER", 0, -1, True, 1.5])
def test_a_code_typed_in_is_never_stored(admin, typed):
    with pytest.raises(DocumentInvalid) as caught:
        save(admin, typed)

    assert [(i.path, i.code) for i in caught.value.issues] == [
        (POINTER, "invalid_data_value")
    ]


def test_an_offer_made_personal_meanwhile_stops_every_later_release(admin):
    promotion = PromotionFactory()
    code = PromotionCodeFactory(promotion=promotion)
    first = save(admin, promotion.pk)
    publish(admin)
    save(admin, offer({}), first.draft_revision)
    publish(admin)
    save(admin, promotion.pk, first.draft_revision + 1)
    schedule = scheduling.schedule_publish(
        admin,
        keys=[HOME],
        reviewed=reviewed_now(HOME),
        when=timezone.now() + timedelta(hours=1),
    )
    code.assigned_to_email = "one@example.test"
    code.save()

    with pytest.raises(DocumentInvalid) as caught:
        publishing.publish_version(admin, key=HOME, number=1)
    type(schedule).objects.update(
        scheduled_for=timezone.now() - timedelta(minutes=1)
    )
    scheduling.run_due()

    assert [i.code for i in caught.value.issues] == ["reference_not_found"]
    schedule.refresh_from_db()
    assert schedule.status == ScheduleStatus.FAILED
    assert [i["code"] for i in schedule.failure] == ["reference_not_found"]
