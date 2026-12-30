"""A campaign's message as blocks (``newsletter.blocks``): what a document may
hold, and what each block shows in the mail."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone, translation
from djmoney.money import Money
from PIL import Image

from emails.recipients import Recipient
from emails.render import render
from emails.types import RenderEnv
from newsletter import coupons, daily, sending
from newsletter.audience import audience_of
from newsletter.blocks import TYPES, clean_content, lacking, new_block
from newsletter.emails import CAMPAIGN
from newsletter.mail import has_text
from newsletter.models import NewsletterCampaign, PauseReason
from newsletter.readiness import blockers_of
from newsletter.starts import STARTS, start_content
from product.catalogue import uses
from product.factories.product import ProductFactory
from product.models import Product, ProductImage
from promotion.enum import PromotionTrigger
from promotion.factories import PromotionCodeFactory, PromotionFactory
from promotion.models import Promotion, PromotionCode, PromotionRedemption
from tenant.storage import TenantFileSystemStorage
from tests.integration.newsletter.conftest import (
    campaign_of,
    show_products,
    shown_product,
    started,
    subscriber,
)
from tests.integration.newsletter.provider import run, state
from tests.utils.golden import assert_golden
from tests.utils.store_settings import switch_store_settings
from user.models.subscription import SubscriptionTopic

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("offers_on")]

GOLDEN = Path(__file__).parent / "golden"


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


def _env(language="en"):
    return RenderEnv(
        language=language, recipient=Recipient("reader@example.test", language)
    )


def _both(name, el, en):
    return {"el": {name: el}, "en": {name: en}}


@pytest.fixture
def picture():
    """A picture in the store's media storage, wider than a mail."""
    held = BytesIO()
    Image.new("RGB", (1200, 600), "red").save(held, "PNG")
    storage = TenantFileSystemStorage()
    name = storage.save(
        "uploads/tinymce/band.png", ContentFile(held.getvalue())
    )
    yield name
    storage.delete(name)


def coupon(code="SPRING10", **fields) -> Promotion:
    """An offer anyone may use."""
    offer = PromotionFactory(
        **{"trigger": PromotionTrigger.CODE, "is_active": True, **fields}
    )
    for language, name in (("el", "Ανοιξιάτικη"), ("en", "Spring offer")):
        offer.set_current_language(language)
        offer.name = name
        offer.save()
    PromotionCodeFactory(promotion=offer, code=code, usage_limit=None)
    return offer


def _whole(topic, picture) -> NewsletterCampaign:
    """One of each block, products in both layouts."""
    campaign = campaign_of(topic, pk=42)
    # The offer first: saving one on the whole order prices every product anew,
    # which would clear the earlier price written below.
    offer = coupon(
        ends_at=datetime(2026, 12, 31, 22, tzinfo=UTC),
        starts_at=None,
        min_subtotal=Money(50, "EUR"),
        first_order_only=True,
    )
    products = [
        shown_product(campaign, 700_001, reduced_from="30.00"),
        shown_product(campaign, 700_002),
        shown_product(campaign, 700_003),
    ]
    campaign.content = {
        "blocks": [
            {**each, "id": f"b{number}"}
            for number, each in enumerate(
                [
                    new_block(
                        "heading", texts=_both("text", "Άνοιξη", "Spring & sun")
                    ),
                    new_block(
                        "picture",
                        settings={"image": picture, "url": "/offers"},
                        texts=_both("alt", "Μια ταινία", "A band"),
                    ),
                    new_block(
                        "text", texts=_both("body", "<p>Γεια</p>", "<p>Hi</p>")
                    ),
                    new_block("line"),
                    new_block(
                        "products",
                        settings={
                            "products": [each.pk for each in products],
                            "per_row": 2,
                        },
                    ),
                    new_block(
                        "products", settings={"products": [products[1].pk]}
                    ),
                    new_block("coupon", settings={"promotion": offer.pk}),
                    new_block(
                        "button",
                        settings={"url": "https://shop.example/offers"},
                        texts=_both("label", "Στο κατάστημα", "To the store"),
                    ),
                ]
            )
        ]
    }
    campaign.save()
    return campaign


@pytest.mark.parametrize("language", ["el", "en"])
def test_golden_mail_of_every_block(topic, picture, language):
    campaign = _whole(topic, picture)
    assert {each["type"] for each in campaign.content["blocks"]} == {
        each.key for each in TYPES.values()
    }

    with patch(
        "django.core.signing.TimestampSigner.timestamp", return_value="1AbCdE"
    ):
        rendered = render(CAMPAIGN, campaign, _env(language))

    assert_golden(
        GOLDEN,
        "newsletter_blocks",
        language,
        {"html": rendered.html, "txt": rendered.text},
    )


def test_a_picture_is_measured_and_drawn_by_its_width(topic, picture):
    campaign = campaign_of(
        topic,
        content={
            "blocks": [
                new_block(
                    "picture",
                    # What the page posts: the upload's answer, no size.
                    settings={"image": TenantFileSystemStorage().url(picture)},
                    texts=_both("alt", "Μια ταινία", "A band"),
                )
            ]
        },
    )

    [block] = campaign.content["blocks"]
    assert block["settings"] == {"image": picture, "width": 1200, "height": 600}
    html = render(CAMPAIGN, campaign, _env()).html
    assert 'width="552"' in html
    assert "/1104/552/contain/" in html


def test_the_blocks_stay_in_the_order_they_are_moved_to(topic):
    campaign = campaign_of(topic, button_url="https://shop.example/offers")
    campaign.content["blocks"].reverse()
    campaign.save()

    html = render(CAMPAIGN, campaign, _env()).html

    assert html.index("/offers") < html.index("See what is new. <a")


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        (None, "not a list of blocks"),
        ({"blocks": [], "more": 1}, "not a list of blocks"),
        ({"blocks": ["text"]}, "no such block"),
        ({"blocks": [{"id": "a", "type": "video@1"}]}, "no such block"),
        ({"blocks": [{"id": "a", "type": "text@2"}]}, "no such block"),
        ({"blocks": [new_block("line")] * 2}, "id is not its own"),
        ({"blocks": [{**new_block("line"), "id": "a b"}]}, "id is not its own"),
        ({"blocks": [{**new_block("line"), "html": "x"}]}, "html"),
        ({"blocks": [new_block("line", settings={"color": "red"})]}, "color"),
        ({"blocks": [new_block("text", texts={"xx": {}})]}, "xx"),
        (
            {"blocks": [new_block("text", texts={"en": {"title": "x"}})]},
            "title",
        ),
        (
            {"blocks": [new_block("products", settings={"per_row": 3})]},
            "per_row",
        ),
        (
            {
                "blocks": [
                    new_block(
                        "products", settings={"products": list(range(1, 14))}
                    )
                ]
            },
            "too long",
        ),
        (
            {
                "blocks": [
                    new_block("button", settings={"url": "javascript:alert(1)"})
                ]
            },
            "valid URL",
        ),
        (
            {
                "blocks": [
                    new_block("button", settings={"url": "//evil.example"})
                ]
            },
            "valid URL",
        ),
        (
            {"blocks": [new_block("picture", settings={"image": "gone.png"})]},
            "cannot be read",
        ),
        (
            {
                "blocks": [
                    new_block("picture", settings={"image": "../../a.png"})
                ]
            },
            "cannot be read",
        ),
        (
            {"blocks": [new_block("picture", settings={"image": "a.SVG"})]},
            "SVG",
        ),
        (
            {
                "blocks": [
                    {**new_block("line"), "id": f"l{n}"} for n in range(41)
                ]
            },
            "at most 40",
        ),
    ],
)
def test_anything_else_is_refused_on_every_write(topic, content, problem):
    campaign = campaign_of(topic)
    before = campaign.content
    campaign.content = content

    with pytest.raises(ValidationError) as refused:
        campaign.save(update_fields=["content"])

    assert problem in " ".join(refused.value.messages)
    assert NewsletterCampaign.objects.get().content == before


def test_a_script_in_a_heading_or_a_label_is_text(topic):
    campaign = campaign_of(
        topic,
        content={
            "blocks": [
                new_block(
                    "heading", texts={"en": {"text": "<script>x</script>"}}
                )
            ]
        },
    )

    html = render(CAMPAIGN, campaign, _env()).html

    assert "<script>" not in html
    assert "&lt;script&gt;x&lt;/script&gt;" in html


def test_a_language_with_one_text_missing_is_not_written(topic):
    campaign = campaign_of(topic, button_url="https://shop.example/offers")
    button = campaign.content["blocks"][1]
    button["texts"]["en"]["label"] = " "
    campaign.save()

    assert [place for place, _block in lacking(campaign.content, "en")] == [2]
    assert (has_text(campaign, "el"), has_text(campaign, "en")) == (True, False)


def test_a_product_switched_off_leaves_the_mail_and_its_block_if_alone(topic):
    campaign = campaign_of(topic)
    shown_product(campaign, 700_001, active=False)

    html = render(CAMPAIGN, campaign, _env()).html

    assert "earbuds-700001" not in html
    assert "Prices on" not in html


def test_a_product_a_campaign_shows_is_in_use(topic):
    """The undo of a catalogue import removes for good what nothing uses."""
    campaign = campaign_of(topic)
    # With no photo, which would be a use of its own.
    first, second = ProductFactory.create_batch(2, num_images=0, num_reviews=0)
    show_products(campaign, first, second)
    ids = [first.pk, second.pk]
    with translation.override("en"):
        assert uses.used(Product, ids) == dict.fromkeys(ids, "Campaigns")

    [*_texts, block] = campaign.content["blocks"]
    # One that is no product of the store points at nothing.
    block["settings"]["products"] = [second.pk, 999_999]
    campaign.save(update_fields=["content"])

    assert set(uses.used(Product, ids)) == {second.pk}
    assert set(
        sending.duplicate(campaign, staff=None).shown_products.values_list(
            "pk", flat=True
        )
    ) == {second.pk}


def test_a_price_is_the_one_of_the_moment_the_mail_is_built(topic):
    campaign = campaign_of(topic)
    product = shown_product(campaign, 700_001)
    before = render(CAMPAIGN, campaign, _env()).text

    type(product).objects.filter(pk=product.pk).update(
        effective_price=Decimal("9.99")
    )

    assert "€9.99" not in before
    assert "€9.99" in render(CAMPAIGN, campaign, _env()).text


@pytest.mark.parametrize(
    ("per_row", "before"),
    [
        (1, "€31.00<br>€62.00 per kilogram</span>"),
        (2, "€31.00 (€62.00 per kilogram)</span>"),
    ],
)
def test_a_price_and_the_one_before_have_their_price_per_unit(
    topic, per_row, before
):
    campaign = campaign_of(topic)
    product = shown_product(campaign, 700_001, reduced_from="31.00")
    type(product).objects.filter(pk=product.pk).update(
        net_quantity=Decimal(500), net_quantity_unit="g"
    )
    campaign.content["blocks"][-1]["settings"]["per_row"] = per_row
    campaign.save(update_fields=["content"])

    mail = render(CAMPAIGN, campaign, _env())

    assert (
        "€24.80, €49.60 per kilogram (was €31.00, €62.00 per kilogram)"
        in mail.text
    )
    assert "<strong>€24.80<br>€49.60 per kilogram</strong>" in mail.html
    assert before in mail.html


class TestCoupon:
    def _campaign(self, topic, offer):
        return campaign_of(
            topic,
            content={
                "blocks": [
                    new_block("coupon", settings={"promotion": offer.pk})
                ]
            },
        )

    def _blockers(self, campaign, starts=None):
        return [
            line
            for line in blockers_of(
                campaign,
                audience_of(campaign),
                starts=starts or timezone.now(),
            )
            if "coupon" in line
        ]

    def test_shows_its_name_code_and_last_day_and_no_price(self, topic):
        # Midnight in Athens: the day before is the last.
        offer = coupon(ends_at=datetime(2027, 1, 31, 22, tzinfo=UTC))

        text = render(
            CAMPAIGN, self._campaign(topic, offer), _env()
        ).text.split("====")[0]

        tag = (
            f"utm_campaign={NewsletterCampaign.objects.get().pk}-spring-offers"
        )
        assert text.strip().splitlines()[-4:] == [
            "Spring offer",
            "Code: SPRING10",
            "Valid until Jan. 31, 2027.",
            (
                "See the offer's terms: https://shop.example/en/offers"
                f"?utm_source=newsletter&utm_medium=email&{tag}"
            ),
        ]

    @pytest.mark.parametrize(
        ("fields", "line"),
        [
            (
                {
                    "min_subtotal": Money("50.00", "EUR"),
                    "min_quantity": 3,
                    "first_order_only": True,
                },
                (
                    "For orders of €50.00 or more · For 3 or more of its products "
                    "· Only for a first order."
                ),
            ),
            ({"min_quantity": 1}, None),
        ],
    )
    def test_its_conditions_are_one_line_when_it_has_any(
        self, topic, fields, line
    ):
        campaign = self._campaign(topic, coupon(**fields))

        text = render(CAMPAIGN, campaign, _env()).text

        assert (line in text) if line else ("For " not in text)

    def test_a_store_with_its_offers_off_has_no_coupon(self, topic):
        campaign = self._campaign(topic, coupon())
        switch_store_settings(PROMOTIONS_ENABLED=False)

        assert len(self._blockers(campaign)) == 1
        assert "SPRING10" not in render(CAMPAIGN, campaign, _env()).html

    @pytest.mark.parametrize(
        "change",
        [
            {"is_active": False},
            {"trigger": PromotionTrigger.AUTOMATIC},
            {"usage_limit_total": 0},
        ],
    )
    def test_one_that_can_no_longer_be_used_blocks_the_send(
        self, topic, change
    ):
        offer = coupon()
        campaign = self._campaign(topic, offer)
        assert self._blockers(campaign) == []

        Promotion.objects.filter(pk=offer.pk).update(**change)

        assert self._blockers(campaign) == [
            (
                "The coupon of block 1 is switched off, used up or not public. "
                "Choose another one."
            )
        ]

    def test_a_personal_code_is_never_shown(self, topic):
        offer = coupon()
        campaign = self._campaign(topic, offer)
        offer.codes.update(assigned_to_email="ada@example.test")

        assert len(self._blockers(campaign)) == 1
        assert "SPRING10" not in render(CAMPAIGN, campaign, _env()).html

    def test_a_code_used_up_after_its_offer_was_read_is_none(self):
        """The offer is read first and its codes after it."""
        offer = coupon()
        offer.codes.update(usage_limit=0)

        with patch.object(
            coupons, "showable_offers", return_value=Promotion.objects.all()
        ):
            assert coupons.coupon_of(offer.pk) is None

    def test_a_code_at_its_limit_moves_to_the_next_or_blocks(self, topic):
        offer = PromotionFactory(trigger=PromotionTrigger.CODE, is_active=True)
        first = PromotionCodeFactory(
            promotion=offer, code="FIRST2", usage_limit=2
        )
        second = PromotionCodeFactory(
            promotion=offer, code="SECOND2", usage_limit=2
        )
        campaign = self._campaign(topic, offer)
        for _ in range(2):
            PromotionRedemption.objects.create(
                promotion=offer, code=first, amount=Money(1, "EUR")
            )

        assert self._blockers(campaign) == []
        rendered = render(CAMPAIGN, campaign, _env()).html
        assert "SECOND2" in rendered
        assert "FIRST2" not in rendered

        for _ in range(2):
            PromotionRedemption.objects.create(
                promotion=offer, code=second, amount=Money(1, "EUR")
            )

        assert len(self._blockers(campaign)) == 1

    def test_it_has_to_last_until_the_last_day_of_sending(self, topic):
        now = timezone.now()
        for number in range(3):
            subscriber(topic, f"r{number}@example.test")
        campaign = self._campaign(
            topic, coupon(ends_at=now + timedelta(hours=30))
        )
        assert self._blockers(campaign) == []

        with patch("newsletter.daily.limit", return_value=1):
            assert daily.last_batch_at(3, now) > now + timedelta(hours=30)
            [problem] = self._blockers(campaign)
        assert "cannot be used on every day the campaign goes out" in problem
        # Nor may it start later than the campaign, or end before a schedule.
        assert len(self._blockers(campaign, now + timedelta(hours=31))) == 1

    def test_one_that_ends_while_the_campaign_goes_out_pauses_it(
        self, topic, sender
    ):
        subscriber(topic, "ada@example.test")
        offer = coupon()
        campaign = started(
            topic,
            sender,
            content={
                "blocks": [
                    new_block("coupon", settings={"promotion": offer.pk})
                ]
            },
        )
        assert sending.obstacle(campaign) is None

        Promotion.objects.filter(pk=offer.pk).update(ends_at=timezone.now())

        assert sending.obstacle(campaign) == PauseReason.COUPON

    def test_one_switched_off_while_the_batch_is_built_mails_nobody(
        self, topic, sender, resend
    ):
        subscriber(topic, "ada@example.test")
        offer = coupon()
        campaign = started(
            topic,
            sender,
            content={
                "blocks": [
                    new_block("coupon", settings={"promotion": offer.pk})
                ]
            },
        )
        Promotion.objects.filter(pk=offer.pk).update(is_active=False)

        # The run had looked before it was switched off.
        with patch("newsletter.sending.obstacle", return_value=None):
            assert run(campaign) == "paused: COUPON"

        assert resend.requests == []
        assert state(campaign) == ("PAUSED", "COUPON")


def test_a_batch_reads_products_and_coupons_once_for_each_language(
    topic, sender, resend
):
    """Whatever the number of its readers. The mails are the same as those
    built one by one."""
    offer = coupon()
    product = shown_product(campaign_of(topic), 700_001)
    blocks = [
        new_block("products", settings={"products": [product.pk]}),
        new_block("coupon", settings={"promotion": offer.pk}),
    ]
    reads = {}
    for readers in (2, 10):
        for number in range(readers):
            subscriber(
                topic,
                f"r{readers}-{number}@example.test",
                language=("el", "en")[number % 2],
            )
        campaign = started(topic, sender, content={"blocks": blocks})
        with CaptureQueriesContext(connection) as queries:
            assert run(campaign) == "batch sent"
        statements = [each["sql"] for each in queries.captured_queries]
        reads[readers] = {
            table: sum(f'FROM "{table}"' in sql for sql in statements)
            for table in (
                Product._meta.db_table,
                ProductImage._meta.db_table,
                PromotionCode._meta.db_table,
            )
        }
        NewsletterCampaign.objects.update(status="SENT")

    # The run looks at the coupon once more before it builds anything:
    # each call reads the promotion (with an EXISTS over promotion_code)
    # and prefetches its publishable codes (2 statements × 3 calls).
    assert (
        reads[2]
        == reads[10]
        == {
            Product._meta.db_table: 2,
            ProductImage._meta.db_table: 2,
            PromotionCode._meta.db_table: 6,
        }
    )
    [_first, (_key, messages)] = resend.requests
    english = next(each for each in messages if "Spring offer" in each["html"])
    alone = render(CAMPAIGN, campaign, _env("en")).html
    cut = "You receive this email"
    assert english["html"].split(cut)[0] == alone.split(cut)[0]


@pytest.mark.parametrize("name", STARTS)
def test_a_starting_point_is_a_document_with_the_same_ids_each_time(name):
    content = start_content(name)

    assert clean_content(content) == content
    assert start_content(name) == content
    assert start_content("nonsense") == {"blocks": []}


def test_an_unfilled_block_blocks_the_send_by_its_place(topic):
    campaign = campaign_of(topic, content={"blocks": [new_block("picture")]})

    found = blockers_of(campaign, audience_of(campaign), starts=timezone.now())

    assert "Block 1 (Picture) is empty. Fill it in, or remove it." in found


def test_a_picture_gone_from_the_files_blocks_the_send_and_not_the_copy(
    topic, sender, picture
):
    campaign = campaign_of(
        topic,
        content={
            "blocks": [
                new_block(
                    "picture",
                    settings={"image": picture},
                    texts=_both("alt", "Μια ταινία", "A band"),
                )
            ]
        },
    )
    TenantFileSystemStorage().delete(picture)

    copy = sending.duplicate(campaign, staff=sender)

    assert copy.content == campaign.content
    found = blockers_of(copy, audience_of(copy), starts=timezone.now())
    assert (
        "The picture of block 1 is gone from the store's files. Upload it "
        "again."
    ) in found


def test_two_layouts_show_the_same_products(topic):
    campaign = campaign_of(topic)
    products = [shown_product(campaign, pk) for pk in (700_001, 700_002)]
    grid = campaign_of(topic)
    show_products(grid, *products, per_row=2)

    # One time for both: the opt-out link is signed with the second it is made in.
    with patch(
        "django.core.signing.TimestampSigner.timestamp", return_value="1AbCdE"
    ):
        listed, two = (
            render(CAMPAIGN, each, _env()) for each in (campaign, grid)
        )

    strip = f"utm_campaign={campaign.pk}-", f"utm_campaign={grid.pk}-"
    assert listed.text.replace(strip[0], "") == two.text.replace(strip[1], "")
    assert isinstance(topic, SubscriptionTopic)
