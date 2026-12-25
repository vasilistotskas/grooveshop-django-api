"""Products an AI app writes (the inputs: ``product_inputs``).

A new product is inactive, and changing an inactive one is tier A: shoppers
see none of it, unless one of them has it in an order, their favourites, a
cart, a review or an alert (``held_by_shoppers``). Everything on a product
shoppers see, its price, its stock and switching it on or off are tier B.
Never the cost price, B2B price lists, loyalty points or deleting.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.files import File
from django.db import transaction
from django.db.models.fields.files import FieldFile
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from djmoney.money import Money
from rest_framework import serializers, status
from rest_framework.exceptions import APIException

from agent.actions.catalog_reads import ProductDetailSerializer
from agent.actions.inputs import (
    locked,
    save_texts,
    set_texts,
    texts_now,
    texts_to_publish,
)
from agent.actions.product_inputs import (
    PRODUCT_TEXTS,
    CreateProductInputSerializer,
    SetPriceInputSerializer,
    SetProductActiveInputSerializer,
    SetStockInputSerializer,
    UpdateInactiveProductInputSerializer,
    UpdateLiveProductInputSerializer,
)
from agent.actions.registry import Action
from agent.enum import Tier
from agent.staff import SCOPE_STAFF_CATALOG_WRITE
from builder.models import MediaAsset
from core.utils.i18n import active_language_code
from core.utils.translations import translation_rows
from order.enum.stock_log_reason import StockLogReason
from order.inventory.stock import StockManager
from product.models.image import ProductImage
from product.models.product import Product
from product.news import news_if_returned
from product.pricing.service import price_paid
from tag.models.tag import Tag
from tag.models.tagged_item import TaggedItem

PRODUCT_IS_ACTIVE = "product_is_active"
PRODUCT_IS_HELD = "product_is_held"
PRODUCT_IS_INACTIVE = "product_is_inactive"


class ProductIsActive(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = PRODUCT_IS_ACTIVE
    default_detail = _(
        "This product is on sale, so its changes need a person's approval. "
        "Use update_live_product, set_price or set_stock."
    )


class ProductIsHeld(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = PRODUCT_IS_HELD
    default_detail = _(
        "This product is not on sale, but customers still see it in an "
        "order, their favourites, a cart, a review or an alert, so its "
        "changes need a person's approval. Use update_live_product, "
        "set_price or set_stock."
    )


class ProductIsInactive(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = PRODUCT_IS_INACTIVE
    default_detail = _(
        "This product is not on sale, so its changes need no approval. Use "
        "update_inactive_product."
    )


#: What a customer has that shows a product as it is now, on sale or not:
#: the order and favourites answers nest the product, a review shows it to
#: everyone, a cart line keeps it and an alert's email names it.
_HOLDERS = ("order_items", "favourited_by", "cart_items", "reviews", "alerts")


def held_by_shoppers(product: Product) -> bool:
    """Whether a customer sees *product* though it is not on sale. Read under
    the product's row lock, which a new holder's foreign key waits for."""
    return any(getattr(product, name).exists() for name in _HOLDERS)


def _set_tags(product: Product, tags: Iterable[Tag]) -> None:
    content_type = ContentType.objects.get_for_model(Product)
    wanted = {tag.pk: tag for tag in tags}
    held = TaggedItem.objects.filter(
        content_type=content_type, object_id=product.pk
    )
    held.exclude(tag_id__in=wanted).delete()
    have = set(held.values_list("tag_id", flat=True))
    for pk, tag in wanted.items():
        if pk not in have:
            TaggedItem.objects.create(
                tag=tag, content_type=content_type, object_id=product.pk
            )


def _add_photos(product: Product, assets: Iterable[MediaAsset]) -> None:
    """Copy each library image into the product's own files, after the
    photos it has: the library may still delete the asset."""
    has_main = ProductImage.objects.filter(
        product=product, is_main=True
    ).exists()
    for asset in assets:
        photo = ProductImage(product=product, is_main=not has_main)
        has_main = True
        name = asset.file.name
        assert name is not None  # a library asset has a file
        with asset.file.open("rb") as stream:
            photo.image.save(name.rsplit("/", 1)[-1], File(stream), save=False)
        for row in translation_rows(asset).all():
            photo.set_current_language(row.language_code)
            photo.alt_text = row.alt
        photo.save()


def _set_fields(product: Product, user: Any, data: dict[str, Any]) -> None:
    """Set what *data* names on *product* beside its texts, unsaved."""
    product.changed_by = user
    for name in ("category", "brand", "vat", "sku", "gtin", "mpn"):
        if name in data:
            setattr(product, name, data[name])
    if "price" in data:
        product.price = Money(data["price"], settings.DEFAULT_CURRENCY)


def create_product(user: Any, data: dict[str, Any]) -> Product:
    product = Product(active=False, stock=data.get("stock", 0))
    _set_fields(product, user, data)
    set_texts(product, data["translations"])
    active = active_language_code()
    product.set_current_language(
        active
        if active in data["translations"]
        else next(iter(data["translations"]))
    )
    product.save()
    if "tags" in data:
        _set_tags(product, data["tags"])
    _add_photos(product, data.get("photos", []))
    return product


def _locked_product(product: Product) -> Product:
    return locked(Product.objects.exclude_deleted(), product, "product")


def update_inactive_product(user: Any, data: dict[str, Any]) -> Product:
    with transaction.atomic():
        product = _locked_product(data["product"])
        if product.active:
            raise ProductIsActive()
        if held_by_shoppers(product):
            raise ProductIsHeld()
        _set_fields(product, user, data)
        if "tags" in data:
            _set_tags(product, data["tags"])
        _add_photos(product, data.get("photos", []))
        product.save()
        save_texts(product, data.get("translations", {}))
        if "stock" in data:
            StockManager.set_stock(
                product.pk,
                data["stock"],
                reason_code=StockLogReason.AI_APP,
                performed_by=user,
            )
            product.refresh_from_db()
    return product


def _locked_seen_product(product: Product) -> Product:
    """The product, locked; refused when shoppers see none of it."""
    product = _locked_product(product)
    if not product.active and not held_by_shoppers(product):
        raise ProductIsInactive()
    return product


def update_live_product(user: Any, data: dict[str, Any]) -> Product:
    with transaction.atomic():
        product = _locked_seen_product(data["product"])
        _set_fields(product, user, data)
        if "tags" in data:
            _set_tags(product, data["tags"])
        product.save()
        save_texts(product, data.get("translations", {}))
    return product


def live_product_now(data: dict[str, Any]) -> dict[str, Any]:
    product = _locked_seen_product(data["product"])
    now: dict[str, Any] = {}
    if "translations" in data:
        now["translations"] = texts_now(product, data["translations"])
    if "category" in data:
        now["category"] = product.category_id
    if "tags" in data:
        now["tags"] = sorted(product.tag_ids)
    return now


def set_price(user: Any, data: dict[str, Any]) -> Product:
    with transaction.atomic():
        product = _locked_product(data["product"])
        product.changed_by = user
        product.price = Money(data["price"], settings.DEFAULT_CURRENCY)
        # ``save``, never a queryset update: it keeps the 30-day price
        # record (``product.pricing.service``).
        product.save(
            update_fields=[
                "price",
                "price_currency",
                "changed_by_id",
                "updated_at",
            ]
        )
    return product


def price_now(data: dict[str, Any]) -> dict[str, Any]:
    product = _locked_product(data["product"])
    return {
        "price": product.price.amount,
        "final_price": product.final_price.amount,
        "price_paid": price_paid(product),
        "vat": product.vat.value,
        "discount": product.discount_percent,
    }


def set_stock(user: Any, data: dict[str, Any]) -> Product:
    with transaction.atomic():
        product = _locked_product(data["product"])
        StockManager.set_stock(
            product.pk,
            data["stock"],
            reason_code=StockLogReason.AI_APP,
            performed_by=user,
        )
        product.refresh_from_db()
    return product


def stock_now(data: dict[str, Any]) -> dict[str, Any]:
    return {"stock": _locked_product(data["product"]).stock}


def set_product_active(user: Any, data: dict[str, Any]) -> Product:
    with transaction.atomic():
        product = _locked_product(data["product"])
        product.changed_by = user
        product.active = data["active"]
        product.save(update_fields=["active", "changed_by_id", "updated_at"])
    return product


def active_now(data: dict[str, Any]) -> dict[str, Any]:
    return {"active": _locked_product(data["product"]).active}


def _promoted(product: Product) -> str:
    """What shoppers pay for *product* with the promotions running now, or
    nothing when those leave its price as it is."""
    paid = price_paid(product)
    if paid == product.final_price.amount:
        return ""
    return str(Money(paid, settings.DEFAULT_CURRENCY))


def product_to_publish(
    data: dict[str, Any],
) -> list[tuple[StrOrPromise, StrOrPromise | FieldFile]]:
    """What putting a product on sale shows: an AI app may have written any
    of it without approval while the product was not on sale."""
    product = _locked_product(data["product"])
    if not data["active"] or product.active:
        return []
    tags = Tag.objects.filter(pk__in=product.tag_ids).order_by("pk")
    values: list[tuple[StrOrPromise, StrOrPromise | FieldFile]] = [
        *texts_to_publish(product, PRODUCT_TEXTS),
        # Made from the first name it had, and kept when that changes.
        (_("Address"), product.storefront_path),
        (_("Price to the shopper"), str(product.final_price)),
        (_("Price with the promotions running now"), _promoted(product)),
        (_("VAT"), f"{product.vat.value}%"),
        (_("Stock"), str(product.stock)),
        (_("Category"), str(product.category or "")),
        (_("Brand"), str(product.brand or "")),
        (_("Tags"), ", ".join(str(tag) for tag in tags)),
        (_("SKU"), product.sku),
        (_("GTIN"), product.gtin or ""),
        (_("MPN"), product.mpn or ""),
        *(
            (_("Photo"), photo.image)
            for photo in ProductImage.objects.filter(product=product).order_by(
                "pk"
            )
        ),
    ]
    return [(label, value) for label, value in values if value]


_TOLD_OF_LOWER_PRICE = _(
    "Shoppers who saved it or set a price alert can be told of the lower price."
)
_TOLD_OF_RESTOCK = _(
    "Shoppers who saved it or asked to know can be told it is back in stock."
)


def price_effects(data: dict[str, Any]) -> list[StrOrPromise]:
    product = data["product"]
    effects: list[StrOrPromise] = []
    if product.discount_percent > 0:
        effects.append(
            _("The product's %(discount)s%% discount stays.")
            % {"discount": product.discount_percent}
        )
    repriced = Product.objects.get(pk=product.pk)
    repriced.price = Money(data["price"], settings.DEFAULT_CURRENCY)
    if promoted := _promoted(repriced):
        effects.append(
            _(
                "With the promotions running now, shoppers will pay "
                "%(price)s until they end."
            )
            % {"price": promoted}
        )
    if product.active and price_paid(repriced) < price_paid(product):
        effects.append(_TOLD_OF_LOWER_PRICE)
    return effects


def stock_effects(data: dict[str, Any]) -> list[StrOrPromise]:
    product = data["product"]
    if product.active and product.stock == 0 and data["stock"] > 0:
        return [_TOLD_OF_RESTOCK]
    return []


def active_effects(data: dict[str, Any]) -> list[StrOrPromise]:
    """Whom putting it on sale tells: what changed since shoppers last saw
    it is told then (``product.news``)."""
    product = data["product"]
    if not data["active"] or product.active:
        return []
    news = news_if_returned(product)
    return [
        *([] if news.lower_price is None else [_TOLD_OF_LOWER_PRICE]),
        *([_TOLD_OF_RESTOCK] if news.back_in_stock else []),
    ]


def _update(
    name: str,
    *,
    title: Any,
    description: Any,
    input_serializer: type[serializers.Serializer],
    run: Any,
    current_state: Any,
    effects: Any = None,
    publishes: Any = None,
    audit_fields: tuple[str, ...] = ("product",),
) -> Action:
    return Action(
        name=name,
        title=title,
        description=description,
        scope=SCOPE_STAFF_CATALOG_WRITE,
        permission="product.change_product",
        tier=Tier.B,
        input_serializer=input_serializer,
        output_serializer=ProductDetailSerializer,
        run=run,
        current_state=current_state,
        effects=effects,
        publishes=publishes,
        features=("catalogue",),
        destructive_hint=True,
        idempotent_hint=True,
        audit_fields=audit_fields,
    )


CREATE_PRODUCT = Action(
    name="create_product",
    title=_("Create a product, not yet on sale"),
    description=_(
        "Creates an inactive product, which shoppers do not see: its texts, "
        "VAT rate, price before VAT and the price a shopper pays (they must "
        "match), and optionally category, brand, tags, SKU, GTIN, MPN, stock "
        "and photos from the media library. A person approves putting it on "
        "sale (set_product_active). Call it once per product."
    ),
    scope=SCOPE_STAFF_CATALOG_WRITE,
    permission="product.add_product",
    tier=Tier.A,
    input_serializer=CreateProductInputSerializer,
    output_serializer=ProductDetailSerializer,
    run=create_product,
    features=("catalogue",),
    destructive_hint=False,
    idempotent_hint=False,
    audit_fields=("category", "brand", "vat", "tags", "photos"),
)

UPDATE_INACTIVE_PRODUCT = Action(
    name="update_inactive_product",
    title=_("Change a product that is not on sale"),
    description=_(
        "Changes a product that is not on sale: any field create_product "
        "takes. Only what is given changes; photos are added. A product on "
        "sale is refused (product_is_active), and so is one a customer "
        "still has in an order, their favourites, a cart, a review or an "
        "alert (product_is_held)."
    ),
    scope=SCOPE_STAFF_CATALOG_WRITE,
    permission="product.change_product",
    tier=Tier.A,
    input_serializer=UpdateInactiveProductInputSerializer,
    output_serializer=ProductDetailSerializer,
    run=update_inactive_product,
    features=("catalogue",),
    destructive_hint=True,
    # Photos are added each time.
    idempotent_hint=False,
    audit_fields=("product", "category", "brand", "vat", "tags", "photos"),
)

UPDATE_LIVE_PRODUCT = _update(
    "update_live_product",
    title=_("Change a product shoppers see"),
    description=_(
        "Asks to change the texts, category or tags of a product on sale, "
        "or of one that customers still see in an order or their "
        "favourites. Shoppers see nothing new until a person approves it in "
        "the store admin (the answer gives the page, adminUrl). Any other "
        "product not on sale is refused (product_is_inactive)."
    ),
    input_serializer=UpdateLiveProductInputSerializer,
    run=update_live_product,
    current_state=live_product_now,
    audit_fields=("product", "category", "tags"),
)

SET_PRICE = _update(
    "set_price",
    title=_("Change a product's price"),
    description=_(
        "Asks to change a product's price, given before VAT and as a shopper "
        "pays it; they must match. Shoppers who saved a product on sale or "
        "set an alert on it can be told of a lower price. Nothing changes "
        "until a person approves it in the store admin."
    ),
    input_serializer=SetPriceInputSerializer,
    run=set_price,
    current_state=price_now,
    effects=price_effects,
)

SET_STOCK = _update(
    "set_stock",
    title=_("Set a product's stock"),
    description=_(
        "Asks to set the number of units in stock (not to add to it). A sale "
        "between the request and the approval refuses it: ask again. "
        "Shoppers who saved a product on sale or set an alert on it can be "
        "told it is back in stock. Nothing changes until a person approves "
        "it in the store admin."
    ),
    input_serializer=SetStockInputSerializer,
    run=set_stock,
    current_state=stock_now,
    effects=stock_effects,
)

SET_PRODUCT_ACTIVE = _update(
    "set_product_active",
    title=_("Put a product on sale or take it off"),
    description=_(
        "Asks to put a product on sale or take it off. Shoppers who saved it "
        "or set an alert on it can be told, when it returns, of a price "
        "lower than they last saw or that it is back in stock. Nothing "
        "changes until a person approves it in the store admin."
    ),
    input_serializer=SetProductActiveInputSerializer,
    run=set_product_active,
    current_state=active_now,
    effects=active_effects,
    publishes=product_to_publish,
)

ACTIONS: tuple[Action, ...] = (
    CREATE_PRODUCT,
    UPDATE_INACTIVE_PRODUCT,
    UPDATE_LIVE_PRODUCT,
    SET_PRICE,
    SET_STOCK,
    SET_PRODUCT_ACTIVE,
)
