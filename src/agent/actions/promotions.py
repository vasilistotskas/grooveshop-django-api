"""Promotions an AI app writes (the inputs: ``promotion_inputs``).

A new promotion is off, and changing one that is off is tier A; switching it
on or off is tier B. Bulk codes and codes for one customer stay in the admin.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Field, Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from djmoney.money import Money
from rest_framework import serializers, status
from rest_framework.exceptions import APIException, PermissionDenied

from agent.actions.inputs import (
    locked,
    save_texts,
    set_texts,
    texts_to_publish,
)
from agent.actions.promotion_inputs import (
    MAX_PROMOTION_ITEMS,
    PROMOTION_TEXTS,
    CreatePromotionInputSerializer,
    SetPromotionActiveInputSerializer,
    UpdateInactivePromotionInputSerializer,
)
from agent.actions.promotion_reads import PromotionDetailSerializer
from agent.actions.registry import Action
from agent.enum import Tier
from agent.staff import SCOPE_STAFF_PROMOTIONS_WRITE, role_has_permission
from promotion.enum import PromotionTrigger
from promotion.managers.promotion import publishable_code_q
from promotion.models.code import PromotionCode
from promotion.models.promotion import Promotion
from promotion.offers import REDUCES_PRICE

PROMOTION_IS_ACTIVE = "promotion_is_active"

#: The most other promotions a proposal's page names.
_OVERLAPS_SHOWN = 10

#: The most codes it names, the first ones made: staff may have made
#: thousands. An app adds none to a promotion that has this many
#: (``_add_code``), so every code it wrote is among them.
_CODES_SHOWN = 20

#: The code of the refusal of one more.
TOO_MANY_CODES = "too_many_codes"

_LIMITS = ("usage_limit_total", "usage_limit_per_customer")

_VALUES = (
    "trigger",
    "benefit_type",
    "benefit_value",
    "target_scope",
    "exclude_discounted_products",
    "min_quantity",
    "buy_quantity",
    "get_quantity",
    "get_discount_percent",
    "first_order_only",
    "stackable",
    "priority",
    "usage_limit_total",
    "usage_limit_per_customer",
    "starts_at",
    "ends_at",
)
_AMOUNTS = ("min_subtotal", "max_discount_amount")
_RELATIONS = (
    "products",
    "categories",
    "excluded_products",
    "excluded_categories",
    "get_products",
)


class PromotionIsActive(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = PROMOTION_IS_ACTIVE
    default_detail = _(
        "This promotion is switched on, so it is not changed here. Edit it in "
        "the admin, or ask to switch it off first."
    )


def _add_code(promotion: Promotion, code: str) -> None:
    if promotion.codes.count() >= _CODES_SHOWN:
        raise serializers.ValidationError(
            {
                "code": [
                    _(
                        "This promotion has %(count)d codes or more. Add "
                        "others in the admin."
                    )
                    % {"count": _CODES_SHOWN}
                ]
            },
            code=TOO_MANY_CODES,
        )
    PromotionCode.objects.create(promotion=promotion, code=code)


def _write(promotion: Promotion, user: Any, data: dict[str, Any]) -> Promotion:
    """Set what *data* names on *promotion* beside its texts and save it, with
    its lists and its new code."""
    if "code" in data and not role_has_permission(
        user, "promotion.add_promotioncode"
    ):
        raise PermissionDenied(
            _("Your role in this store does not allow adding a code.")
        )
    for name in _VALUES:
        if name in data:
            setattr(promotion, name, data[name])
    for name in _AMOUNTS:
        if name in data:
            setattr(
                promotion,
                name,
                Money(data[name], settings.DEFAULT_CURRENCY),
            )
    try:
        # The model's own rules on the values and dates, as the admin's.
        promotion.full_clean(exclude=["uuid"], validate_unique=False)
    except DjangoValidationError as error:
        # The codes the model gave each field stay on its messages.
        raise serializers.ValidationError(
            serializers.as_serializer_error(error), code="invalid"
        ) from error
    promotion.save()
    for name in _RELATIONS:
        if name in data:
            getattr(promotion, name).set(data[name])
    if "code" in data:
        _add_code(promotion, data["code"])
    return promotion


def create_promotion(user: Any, data: dict[str, Any]) -> Promotion:
    with transaction.atomic():
        promotion = Promotion(is_active=False)
        set_texts(promotion, data["translations"])
        return _write(promotion, user, data)


def _locked_promotion(promotion: Promotion) -> Promotion:
    return locked(Promotion.objects.all(), promotion, "promotion")


def update_inactive_promotion(user: Any, data: dict[str, Any]) -> Promotion:
    with transaction.atomic():
        promotion = _locked_promotion(data["promotion"])
        if promotion.is_active:
            raise PromotionIsActive()
        _write(promotion, user, data)
        save_texts(promotion, data.get("translations", {}))
    return promotion


def active_now(data: dict[str, Any]) -> dict[str, Any]:
    return {"active": _locked_promotion(data["promotion"]).is_active}


def set_promotion_active(user: Any, data: dict[str, Any]) -> Promotion:
    with transaction.atomic():
        promotion = _locked_promotion(data["promotion"])
        promotion.is_active = data["active"]
        promotion.save(update_fields=["is_active", "updated_at"])
    return promotion


def _listed(names: list[str], total: int) -> str:
    """*names*, and how many of *total* they leave out."""
    listed = ", ".join(names)
    if total > len(names):
        more = _("and %(count)d more") % {"count": total - len(names)}
        return f"{listed}, {more}"
    return listed


def _field(name: str) -> Field:
    field = Promotion._meta.get_field(name)
    assert isinstance(field, Field)
    return field


def _value(promotion: Promotion, name: str) -> StrOrPromise:
    """The value of one of the promotion's own fields, as a person reads it;
    empty when it sets nothing."""
    value = getattr(promotion, name)
    if value is None and name in _LIMITS:
        return _("No limit")
    if value is None or value is False:
        return ""
    if value is True:
        return _("Yes")
    if isinstance(value, datetime):
        return str(timezone.localtime(value, timezone.get_default_timezone()))
    if _field(name).choices:
        return getattr(promotion, f"get_{name}_display")()
    return str(value)


def promotion_to_publish(
    data: dict[str, Any],
) -> list[tuple[StrOrPromise, StrOrPromise]]:
    """What switching a promotion on gives, to whom and when: an AI app may
    have written any of it without approval while it was off."""
    promotion = _locked_promotion(data["promotion"])
    if not data["active"] or promotion.is_active:
        return []
    values: list[tuple[StrOrPromise, StrOrPromise]] = [
        *texts_to_publish(promotion, PROMOTION_TEXTS)
    ]
    for name in (*_VALUES, *_AMOUNTS):
        label = _field(name).verbose_name
        values.append((label, _value(promotion, name)))
    for name in _RELATIONS:
        related = getattr(promotion, name)
        rows = related.order_by("pk").prefetch_related("translations")
        values.append(
            (
                _field(name).verbose_name,
                _listed(
                    [f"{row} ({row.pk})" for row in rows[:MAX_PROMOTION_ITEMS]],
                    related.count(),
                ),
            )
        )
    codes = promotion.codes.filter(is_active=True).order_by("pk")
    values.append(
        (
            _("Codes"),
            _listed([row.code for row in codes[:_CODES_SHOWN]], codes.count()),
        )
    )
    return [(label, value) for label, value in values if value]


def switching_on_effects(data: dict[str, Any]) -> list[StrOrPromise]:
    """What switching a promotion on changes beside its own switch: nothing,
    once it is on."""
    promotion = data["promotion"]
    if not data["active"] or promotion.is_active:
        return []
    effects: list[StrOrPromise] = []
    if Promotion.objects.filter(REDUCES_PRICE, pk=promotion.pk).exists():
        effects.append(_("It changes the prices shoppers see."))
    if (
        promotion.trigger == PromotionTrigger.CODE
        and promotion.codes.filter(publishable_code_q()).exists()
    ):
        effects.append(
            _(
                "A code of it is shown to every shopper, on the offers page "
                "and at checkout: it is not a secret."
            )
        )
    start = max(promotion.starts_at or timezone.now(), timezone.now())
    others = Promotion.objects.filter(
        Q(ends_at__isnull=True) | Q(ends_at__gt=start), is_active=True
    ).exclude(pk=promotion.pk)
    if promotion.ends_at:
        others = others.filter(
            Q(starts_at__isnull=True) | Q(starts_at__lt=promotion.ends_at)
        )
    others = others.order_by("priority", "pk")
    effects += [
        _("Also switched on in this period: %(name)s.") % {"name": other}
        for other in others[:_OVERLAPS_SHOWN]
    ]
    if (more := others.count() - _OVERLAPS_SHOWN) > 0:
        effects.append(_("And %(count)d more.") % {"count": more})
    return effects


CREATE_PROMOTION = Action(
    name="create_promotion",
    title=_("Create a promotion, switched off"),
    description=_(
        "Creates a promotion that is switched off, so nothing changes for "
        "shoppers: its texts, what it gives, what it applies to and its "
        "conditions, and optionally one coupon code. Once it is on, that "
        "code is shown to every shopper on the offers page and at checkout; "
        "a code for one customer is made in the admin. Uses have no limit "
        "unless one is given. A person approves switching it on "
        "(set_promotion_active). Call it once per promotion."
    ),
    scope=SCOPE_STAFF_PROMOTIONS_WRITE,
    permission="promotion.add_promotion",
    tier=Tier.A,
    input_serializer=CreatePromotionInputSerializer,
    output_serializer=PromotionDetailSerializer,
    run=create_promotion,
    features=("promotions",),
    destructive_hint=False,
    idempotent_hint=False,
    audit_fields=(
        "products",
        "categories",
        "excluded_products",
        "excluded_categories",
        "get_products",
    ),
)

UPDATE_INACTIVE_PROMOTION = Action(
    name="update_inactive_promotion",
    title=_("Change a promotion that is switched off"),
    description=_(
        "Changes a promotion that is switched off. Only what is given "
        "changes; a code given is added, until it has too many "
        "(too_many_codes), and is shown to every shopper once the promotion "
        "is on. A promotion that is on is refused (promotion_is_active)."
    ),
    scope=SCOPE_STAFF_PROMOTIONS_WRITE,
    permission="promotion.change_promotion",
    tier=Tier.A,
    input_serializer=UpdateInactivePromotionInputSerializer,
    output_serializer=PromotionDetailSerializer,
    run=update_inactive_promotion,
    features=("promotions",),
    destructive_hint=True,
    # A code given is added.
    idempotent_hint=False,
    audit_fields=(
        "promotion",
        "products",
        "categories",
        "excluded_products",
        "excluded_categories",
        "get_products",
    ),
)

SET_PROMOTION_ACTIVE = Action(
    name="set_promotion_active",
    title=_("Switch a promotion on or off"),
    description=_(
        "Asks to switch a promotion on or off. It is refused while the "
        "promotion lacks what it needs (its products, gift or code). Nothing "
        "changes until a person approves it in the store admin."
    ),
    scope=SCOPE_STAFF_PROMOTIONS_WRITE,
    permission="promotion.change_promotion",
    tier=Tier.B,
    input_serializer=SetPromotionActiveInputSerializer,
    output_serializer=PromotionDetailSerializer,
    run=set_promotion_active,
    current_state=active_now,
    effects=switching_on_effects,
    publishes=promotion_to_publish,
    features=("promotions",),
    destructive_hint=True,
    idempotent_hint=True,
    audit_fields=("promotion",),
)

ACTIONS: tuple[Action, ...] = (
    CREATE_PROMOTION,
    UPDATE_INACTIVE_PROMOTION,
    SET_PROMOTION_ACTIVE,
)
