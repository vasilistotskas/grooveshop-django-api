"""The store answers a review: what it may say, who reads it, who is told.

* one answer per review, on an approved review only, edited and removed with
  a history that names the staff member;
* refused when empty, too long, with a link, an email address or a phone;
* served with an approved review, signed with the store's name;
* the customer is told once, only if they asked on the review;
* nothing of the thread outlives the review or its customer's account.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.contrib.admin.sites import site
from django.core import mail
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from rest_framework.request import Request
from rest_framework.test import APIClient, APIRequestFactory
from simple_history.utils import get_history_model_for_model

from agent.actions.reviews import review_to_read
from agent.staff_views import StaffAgentReviewsView
from core.cache.invalidation import surfaces_invalidated_by
from emails import optout
from emails.models import EVERY_MARKETING_TYPE, EmailOptOut
from emails.registry import registry
from notification.enum import NotificationCategoryEnum
from notification.models.notification import Notification
from notification.models.user import NotificationUser
from product import review_answers
from product.enum.review import ReviewStatus
from product.factories.product import ProductFactory
from product.factories.review import (
    ProductReviewFactory,
    ProductReviewTranslationFactory,
)
from product.models.review import ProductReview
from product.models.review_answer import ANSWER_MAX_LENGTH, ReviewAnswer
from product.review_answers import answer_review, clean_answer, remove_answer
from product.tasks import send_review_answer_notice
from tenant.credentials import tenant_site_name
from tests.utils.concurrency import in_thread
from tests.utils.staff import (
    bind_store_tenant,
    stamp_platform_identity,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from user.factories.account import UserAccountFactory
from user.services.gdpr import anonymise_and_delete_user, compile_user_data
from user.services.subscription import lock_account

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
    pytest.mark.usefixtures("open_email_gates"),
]

History = get_history_model_for_model(ReviewAnswer)
TEXT = "Thank you, Maria. We sent the maker your remark."
SKIPPED = {"status": "skipped", "reason": "nothing_to_tell"}


@pytest.fixture
def owner():
    return UserAccountFactory(
        num_addresses=0,
        is_superuser=False,
        first_name="Maria",
        last_name="Papadopoulou",
        language_code="en",
    )


@pytest.fixture
def staff():
    return stamp_platform_identity(
        UserAccountFactory(num_addresses=0, admin=True)
    )


@pytest.fixture
def product():
    return ProductFactory(num_images=0, num_reviews=0)


@pytest.fixture
def api(owner):
    client = APIClient()
    client.force_authenticate(user=owner)
    return client


@pytest.fixture
def review(owner, product):
    return _review(owner, product)


def _review(owner, product, status=ReviewStatus.TRUE, **fields):
    return ProductReviewFactory(
        product=product,
        user=owner,
        rate=4,
        status=status,
        translations=[
            ProductReviewTranslationFactory.build(
                language_code="el", comment="Έσπασε", master=None
            )
        ],
        **fields,
    )


def _answer(staff, review, text=TEXT, language="en"):
    return answer_review(staff, review.pk, text=text, language=language)


def _detail(review):
    return reverse("product-review-detail", args=[review.pk])


def _listed(product):
    response = APIClient().get(reverse("product-reviews", args=[product.pk]))
    assert response.status_code == 200
    [row] = response.json()["results"]
    return row


class TestTheText:
    @pytest.mark.parametrize(
        ("text", "code"),
        [
            ("", review_answers.ANSWER_EMPTY),
            ("  \r\n\t ", review_answers.ANSWER_EMPTY),
            ("\u200b\u2060", review_answers.ANSWER_EMPTY),
            ("α" * (ANSWER_MAX_LENGTH + 1), review_answers.ANSWER_TOO_LONG),
            (
                "Write to shop@example.com",
                review_answers.ANSWER_HAS_CONTACT_DETAILS,
            ),
            (
                "Κάλεσε στο 210 1234567",
                review_answers.ANSWER_HAS_CONTACT_DETAILS,
            ),
            # An order number that reads as a Cypriot phone: the message
            # quotes it, so staff see which number to take out.
            (
                "Η παραγγελία 22345678 εστάλη",
                review_answers.ANSWER_HAS_CONTACT_DETAILS,
            ),
            ("See https://example.com/x", review_answers.ANSWER_HAS_LINK),
            ("Δες το κατάστημα.gr", review_answers.ANSWER_HAS_LINK),
            ("Δες το example.gr", review_answers.ANSWER_HAS_LINK),
        ],
    )
    def test_is_refused(self, text, code):
        with pytest.raises(ValidationError) as refused:
            clean_answer(text)
        assert refused.value.code == code

    def test_of_the_full_length_is_kept_with_its_lines(self):
        text = "α\n" * (ANSWER_MAX_LENGTH // 2 - 1) + "αα"
        assert len(text) == ANSWER_MAX_LENGTH
        assert clean_answer(f"  {text.replace('\n', '\r\n')} ") == text

    def test_a_refusal_writes_nothing(self, staff, review):
        with pytest.raises(ValidationError):
            _answer(staff, review, text="www.example.gr")
        assert ReviewAnswer.objects.count() == 0
        assert History.objects.count() == 0


class TestWriting:
    def test_one_answer_edited_and_removed_with_its_history(
        self, staff, review
    ):
        _answer(staff, review)
        edited = _answer(staff, review, text="We changed it for you.")

        assert ReviewAnswer.objects.count() == 1
        assert edited.edited_at is not None
        assert remove_answer(staff, review.pk) is True
        assert ReviewAnswer.objects.count() == 0
        assert list(
            History.objects.order_by("history_id").values_list(
                "history_type", "text", "history_user_id"
            )
        ) == [
            ("+", TEXT, staff.pk),
            ("~", "We changed it for you.", staff.pk),
            ("-", "We changed it for you.", staff.pk),
        ]

    def test_a_new_answer_is_not_edited(self, staff, review):
        answer = _answer(staff, review)
        assert answer.edited_at is None
        assert answer.written_by_staff_id == staff.pk

    def test_the_same_text_again_changes_nothing(self, staff, review):
        _answer(staff, review)
        again = _answer(staff, review, text=f" {TEXT}\r\n")
        assert again.edited_at is None
        assert History.objects.count() == 1

    @pytest.mark.parametrize("status", [ReviewStatus.NEW, ReviewStatus.FALSE])
    def test_only_an_approved_review_is_answered(
        self, staff, owner, product, status
    ):
        review = _review(owner, product, status)
        with pytest.raises(ValidationError) as refused:
            _answer(staff, review)
        assert refused.value.code == review_answers.REVIEW_NOT_APPROVED
        assert ReviewAnswer.objects.count() == 0

    def test_a_language_the_platform_lacks_is_refused(self, staff, review):
        with pytest.raises(ValidationError) as refused:
            _answer(staff, review, language="de")
        assert refused.value.code == review_answers.ANSWER_LANGUAGE_UNKNOWN

    def test_a_review_that_is_gone_is_refused(self, staff):
        with pytest.raises(ValidationError) as refused:
            answer_review(staff, 0, text=TEXT, language="en")
        assert refused.value.code == review_answers.REVIEW_GONE

    def test_removing_none_is_no_change(self, staff, review):
        assert remove_answer(staff, review.pk) is False
        assert History.objects.count() == 0

    def test_the_database_holds_one_answer_per_review(self, staff, review):
        _answer(staff, review)
        with pytest.raises(IntegrityError), transaction.atomic():
            ReviewAnswer.objects.create(
                review=review, text="Another", language_code="en"
            )

    def test_a_change_purges_the_cached_reviews(self):
        assert surfaces_invalidated_by(ReviewAnswer) == ["products"]


@pytest.mark.django_db(transaction=True)
def test_two_first_answers_at_once_leave_one(staff, review):
    failures: list[BaseException] = []
    with transaction.atomic():
        _answer(staff, review, text="First.")
        second = in_thread(
            lambda: _answer(staff, review, text="Second."), failures
        )
        blocked = second.blocked_within(timeout=10)
    second.finish(timeout=10)

    assert failures == []
    assert blocked
    assert [each.text for each in ReviewAnswer.objects.all()] == ["Second."]


class TestReading:
    def test_everybody_reads_it_signed_with_the_store(
        self, staff, review, product
    ):
        answer = _answer(staff, review)

        row = _listed(product)

        written = row["answer"].pop("createdAt")
        assert written.startswith(f"{answer.created_at:%Y-%m-}")
        assert row["answer"] == {
            "text": TEXT,
            "language": "en",
            "storeName": tenant_site_name(),
            "editedAt": None,
        }
        assert "notifyOnAnswer" not in row

    def test_null_without_one(self, review, product):
        assert _listed(product)["answer"] is None

    def test_it_waits_with_a_review_its_customer_changed(
        self, staff, api, review, product
    ):
        _answer(staff, review)

        changed = api.patch(_detail(review), {"rate": 9}, format="json").json()

        assert changed["status"] == ReviewStatus.NEW
        assert changed["answer"] is None
        ProductReview.objects.filter(pk=review.pk).moderate(ReviewStatus.TRUE)
        assert _listed(product)["answer"]["text"] == TEXT

    def test_the_customer_reads_it_among_their_own(
        self, staff, api, owner, review, product
    ):
        _answer(staff, review)
        account = api.get(
            reverse("user-account-product-reviews", args=[owner.pk])
        )
        one = api.get(
            reverse("product-review-user-product-review", args=[product.pk])
        )
        assert account.json()["results"][0]["answer"]["text"] == TEXT
        assert one.json()["answer"]["text"] == TEXT

    def test_the_ai_apps_list_tells_which_are_answered(
        self, staff, review, product
    ):
        other = _review(UserAccountFactory(num_addresses=0), product)
        _answer(staff, review)
        view = StaffAgentReviewsView()

        rows = {
            row["id"]: row
            for row in view.get(Request(APIRequestFactory().get("/"))).data
        }

        assert rows[review.pk]["answer"] == TEXT
        assert rows[review.pk]["answered_at"] is not None
        assert rows[other.pk]["answer"] == ""
        assert rows[other.pk]["answered_at"] is None

    def test_the_approval_of_an_ai_proposal_shows_it(self, staff, review):
        assert len(review_to_read({"review": review})) == 2
        _answer(staff, review)
        review = ProductReview.objects.get(pk=review.pk)
        assert str(review_to_read({"review": review})[-1]) == (
            f"The store's answer, shown with it: {TEXT}"
        )


class TestTheCustomersChoice:
    def _create(self, api, product, **extra):
        with patch("product.views.review.store_setting", return_value=False):
            response = api.post(
                reverse("product-review-list"),
                {
                    "product": product.pk,
                    "rate": 8,
                    "translations": {"en": {"comment": "Good"}},
                    **extra,
                },
                format="json",
            )
        assert response.status_code == 201, response.data
        return response.json()

    def test_nobody_is_told_unless_they_ask(self, api, product):
        assert self._create(api, product)["notifyOnAnswer"] is False

    def test_it_is_kept_and_only_the_customer_reads_it(self, api, product):
        created = self._create(api, product, notifyOnAnswer=True)
        assert created["notifyOnAnswer"] is True
        review = ProductReview.objects.get()
        ProductReview.objects.filter(pk=review.pk).moderate(ReviewStatus.TRUE)

        assert api.get(_detail(review)).json()["notifyOnAnswer"] is True
        assert APIClient().get(_detail(review)).json()["notifyOnAnswer"] is None

    def test_changing_it_alone_keeps_the_review_approved(self, api, review):
        changed = api.patch(
            _detail(review), {"notifyOnAnswer": True}, format="json"
        ).json()
        assert changed["status"] == ReviewStatus.TRUE
        assert changed["notifyOnAnswer"] is True

    def test_an_update_that_leaves_it_out_keeps_it(self, api, owner, product):
        review = _review(owner, product, notify_on_answer=True)
        response = api.put(
            _detail(review),
            {
                "product": product.pk,
                "rate": 4,
                "translations": {"el": {"comment": "Έσπασε"}},
            },
            format="json",
        )
        assert response.status_code == 200, response.data
        assert ProductReview.objects.get().notify_on_answer is True

    def test_staff_cannot_turn_it_on(self, review):
        tenant = store_tenant("answer_staff")
        previous = bind_store_tenant(tenant)
        try:
            client = APIClient()
            client.force_authenticate(user=store_staff(tenant))
            response = client.patch(
                _detail(review), {"notifyOnAnswer": True}, format="json"
            )
        finally:
            unbind_store_tenant(previous)
        assert response.status_code == 200, response.data
        assert ProductReview.objects.get().notify_on_answer is False


class TestTellingTheCustomer:
    @pytest.fixture
    def asked(self, owner, product):
        return _review(owner, product, notify_on_answer=True)

    def test_once_by_email_and_in_their_account(self, staff, asked, owner):
        _answer(staff, asked)
        _answer(staff, asked, text="We changed it for you.")
        remove_answer(staff, asked.pk)
        _answer(staff, asked, text="Written again.")

        [message] = mail.outbox
        assert message.to == [owner.email]
        assert TEXT in message.body
        assert "/account/reviews" in message.body
        assert "List-Unsubscribe" in message.extra_headers
        [told] = NotificationUser.objects.all()
        assert told.user_id == owner.pk
        assert told.notification.link == "/account/reviews"
        assert told.notification.category == NotificationCategoryEnum.REVIEW
        assert told.notification.notification_type == ""
        assert {
            row.language_code: row.title
            for row in told.notification.translations.all()
        } == {
            "el": "Το κατάστημα απάντησε στην κριτική σας",
            "en": "The store answered your review",
        }
        assert ProductReview.objects.get().answer_notified_at is not None

    def test_the_link_opens_with_the_account_page_off(self, staff, asked):
        with patch(
            "product.emails.tenant_features.feature_on",
            side_effect=lambda name: name != "account_reviews",
        ):
            _answer(staff, asked)
        path = f"{asked.product.storefront_path}#reviews"
        assert Notification.objects.get().link == path
        assert path in mail.outbox[0].body

    def test_not_when_they_did_not_ask(self, staff, review):
        _answer(staff, review)
        assert mail.outbox == []
        assert not Notification.objects.exists()
        assert ProductReview.objects.get().answer_notified_at is None

    def test_no_email_to_one_who_declined_the_type(self, staff, asked, owner):
        optout.opt_out(
            owner.email,
            "product.review_answered",
            source=EmailOptOut.Source.ACCOUNT,
        )
        _answer(staff, asked)
        assert mail.outbox == []
        assert NotificationUser.objects.count() == 1
        assert ProductReview.objects.get().answer_notified_at is not None

    @pytest.mark.parametrize(
        "gone", ["answer", "approval", "wish", "account", "told"]
    )
    def test_not_once_there_is_nothing_to_tell(self, staff, asked, owner, gone):
        with patch.object(send_review_answer_notice, "apply_async"):
            _answer(staff, asked)
        if gone == "answer":
            remove_answer(staff, asked.pk)
        elif gone == "approval":
            ProductReview.objects.filter(pk=asked.pk).moderate(
                ReviewStatus.FALSE
            )
        elif gone == "wish":
            ProductReview.objects.update(notify_on_answer=False)
        elif gone == "told":  # by a copy of the task that ran first
            ProductReview.objects.update(answer_notified_at=timezone.now())
        else:
            type(owner).objects.filter(pk=owner.pk).update(is_active=False)

        assert send_review_answer_notice.run(asked.pk) == SKIPPED
        assert mail.outbox == []
        assert not Notification.objects.exists()

    def test_a_failed_email_leaves_the_retry_its_work(self, staff, asked):
        with patch.object(send_review_answer_notice, "apply_async"):
            _answer(staff, asked)
        with (
            patch("product.tasks.send_email", side_effect=OSError),
            pytest.raises(OSError),
        ):
            send_review_answer_notice.run(asked.pk)
        assert ProductReview.objects.get().answer_notified_at is None

        assert send_review_answer_notice.run(asked.pk)["status"] == "sent"
        assert len(mail.outbox) == 1


class TestTheLaterChoiceWins:
    """A stop of the email, then a new wish on a review, and the reverse."""

    TYPE = "product.review_answered"
    OTHER_TYPE = "product.restock_alert"

    def _stop(self, owner, type_key=TYPE):
        optout.opt_out(owner.email, type_key, source=EmailOptOut.Source.ACCOUNT)

    def _stopped(self, owner, type_key=TYPE):
        return optout.is_opted_out(owner.email, registry.get(type_key))

    def _tick(self, api, review, **extra):
        response = api.patch(
            _detail(review), {"notifyOnAnswer": True, **extra}, format="json"
        )
        assert response.status_code == 200, response.data

    @pytest.mark.parametrize("type_key", [TYPE, EVERY_MARKETING_TYPE])
    def test_a_new_wish_brings_the_email_back(
        self, staff, api, owner, review, type_key
    ):
        self._stop(owner, type_key)

        self._tick(api, review)
        _answer(staff, review)

        assert [each.to for each in mail.outbox] == [[owner.email]]
        assert NotificationUser.objects.count() == 1
        # "Stop all" still stops the rest.
        assert self._stopped(owner, self.OTHER_TYPE) is (
            type_key == EVERY_MARKETING_TYPE
        )

    def test_so_does_one_made_with_the_review(self, api, owner, product):
        self._stop(owner)
        with patch("product.views.review.store_setting", return_value=False):
            response = api.post(
                reverse("product-review-list"),
                {
                    "product": product.pk,
                    "rate": 8,
                    "translations": {"en": {"comment": "Good"}},
                    "notifyOnAnswer": True,
                },
                format="json",
            )
        assert response.status_code == 201, response.data
        assert not self._stopped(owner)

    def test_a_wish_sent_again_with_an_edit_is_no_new_one(
        self, api, owner, product
    ):
        review = _review(owner, product, notify_on_answer=True)
        self._stop(owner)
        self._tick(api, review, rate=9)
        assert self._stopped(owner)

    def test_a_review_told_of_already_lifts_nothing(self, api, owner, product):
        review = _review(owner, product, answer_notified_at=timezone.now())
        self._stop(owner)
        self._tick(api, review)
        assert self._stopped(owner)

    def test_the_wishes_made_before_the_stop_end(self, api, owner, review):
        def another(**fields):
            return _review(
                fields.pop("user", owner),
                ProductFactory(num_images=0, num_reviews=0),
                notify_on_answer=True,
                **fields,
            )

        earlier = another()
        told = another(answer_notified_at=timezone.now())
        somebody_elses = another(user=UserAccountFactory(num_addresses=0))
        self._stop(owner)

        self._tick(api, review)

        assert set(
            ProductReview.objects.filter(notify_on_answer=True).values_list(
                "pk", flat=True
            )
        ) == {review.pk, told.pk, somebody_elses.pk}
        assert not ProductReview.objects.get(pk=earlier.pk).notify_on_answer

    def test_without_a_stop_the_other_wishes_stay(self, api, owner, review):
        earlier = _review(
            owner,
            ProductFactory(num_images=0, num_reviews=0),
            notify_on_answer=True,
        )
        self._tick(api, review)
        assert ProductReview.objects.get(pk=earlier.pk).notify_on_answer

    def test_staff_lift_nothing(self, owner, review):
        self._stop(owner)
        tenant = store_tenant("answer_consent")
        previous = bind_store_tenant(tenant)
        try:
            client = APIClient()
            client.force_authenticate(user=store_staff(tenant))
            self._tick(client, review)
        finally:
            unbind_store_tenant(previous)
        assert self._stopped(owner)

    def test_the_wish_and_its_consent_are_saved_together(
        self, api, owner, review
    ):
        self._stop(owner)
        with (
            patch(
                "product.review_answers.subscription.set_marketing_preferences",
                side_effect=RuntimeError("halfway"),
            ),
            pytest.raises(RuntimeError, match="halfway"),
        ):
            self._tick(api, review)
        assert not ProductReview.objects.get(pk=review.pk).notify_on_answer
        assert self._stopped(owner)


@pytest.mark.django_db(transaction=True)
def test_an_edit_waits_for_the_account_before_it_holds_the_review(
    api, owner, review
):
    """The erasure locks the account and then deletes its reviews, so an edit
    that held the review while it waited for the account would deadlock."""
    failures: list[BaseException] = []

    def edit():
        response = api.patch(
            _detail(review), {"notifyOnAnswer": True}, format="json"
        )
        assert response.status_code == 200, response.data

    with transaction.atomic():
        lock_account(owner.pk)
        editing = in_thread(edit, failures)
        blocked = editing.blocked_within(timeout=10)
        held = ProductReview.objects.select_for_update(nowait=True)
        assert held.get(pk=review.pk) == review
    editing.finish(timeout=10)

    assert failures == []
    assert blocked
    assert ProductReview.objects.get().notify_on_answer


@pytest.mark.django_db(transaction=True)
def test_an_edit_and_a_bulk_approval_of_its_customers_reviews_both_finish(
    api, owner
):
    """The approval takes the reviews in id order. An edit that held its own
    and then reached for an older one, to end the wish made on it, met the
    approval coming the other way: "deadlock detected"."""
    older, edited = (
        _review(
            owner,
            ProductFactory(num_images=0, num_reviews=0),
            ReviewStatus.NEW,
            notify_on_answer=wish,
        )
        for wish in (True, False)
    )
    assert older.pk < edited.pk
    optout.opt_out(
        owner.email,
        review_answers.ANSWERED_EMAIL,
        source=EmailOptOut.Source.ACCOUNT,
    )
    failures: list[BaseException] = []

    def edit():
        response = api.patch(
            _detail(edited), {"notifyOnAnswer": True}, format="json"
        )
        assert response.status_code == 200, response.data

    # The approval, paused between its two reviews.
    with transaction.atomic():
        ProductReview.objects.filter(pk=older.pk).moderate(ReviewStatus.TRUE)
        editing = in_thread(edit, failures)
        blocked = editing.blocked_within(timeout=10)
        ProductReview.objects.filter(pk=edited.pk).moderate(ReviewStatus.TRUE)
    editing.finish(timeout=10)

    assert failures == []
    assert blocked
    assert list(
        ProductReview.objects.order_by("pk").values_list(
            "status", "notify_on_answer"
        )
    ) == [(ReviewStatus.TRUE, False), (ReviewStatus.TRUE, True)]


class TestErasure:
    def test_the_history_goes_with_the_account(self, staff, review, owner):
        _answer(staff, review)
        _answer(staff, review, text="Maria, we changed it.")
        other = _review(
            UserAccountFactory(num_addresses=0),
            ProductFactory(num_images=0, num_reviews=0),
        )
        _answer(staff, other)

        anonymise_and_delete_user(owner)

        for model in (ReviewAnswer, History):
            assert [row.review_id for row in model.objects.all()] == [other.pk]

    def test_also_an_answer_removed_before(self, staff, review, api):
        _answer(staff, review)
        remove_answer(staff, review.pk)
        assert History.objects.count() == 2

        assert api.delete(_detail(review)).status_code == 204
        assert History.objects.count() == 0

    def test_the_export_holds_the_answer(self, staff, review, owner):
        answer = _answer(staff, review)
        [exported] = compile_user_data(owner)["reviews"]
        assert exported["notify_on_answer"] is False
        assert exported["answer_notified_at"] is None
        assert exported["store_answer"] == {
            "text": TEXT,
            "language": "en",
            "created_at": timezone.localtime(answer.created_at).isoformat(),
            "edited_at": None,
        }


class TestTheAdmin:
    @pytest.fixture
    def staff_client(self, staff):
        client = Client()
        client.force_login(
            staff, backend="tenant.auth_backends.PlatformStaffBackend"
        )
        return client

    def _url(self, name, review):
        return reverse(f"admin:product_productreview_{name}", args=[review.pk])

    def test_answer_edit_and_remove(self, staff_client, review):
        url = self._url("answer_review", review)
        opened = staff_client.get(url)
        assert opened.status_code == 200
        # The customer wrote in Greek.
        assert opened.context["form"]["language"].value() == "el"

        saved = staff_client.post(
            url, {"_form_submitted": "on", "text": TEXT, "language": "en"}
        )

        assert saved["HX-Redirect"] == self._url("change", review)
        assert ReviewAnswer.objects.get().text == TEXT
        assert staff_client.get(url).context["form"]["text"].value() == TEXT
        change = self._url("change", review)
        page = staff_client.get(change).content.decode()
        # The answer itself, and its first history row.
        assert page.count(TEXT) == 2
        assert "<strong>Created</strong>" in page

        remove = self._url("remove_answer", review)
        assert staff_client.get(remove).status_code == 200
        staff_client.post(remove, {"_form_submitted": "on"})
        assert not ReviewAnswer.objects.exists()
        assert "<strong>Removed</strong>" in (
            staff_client.get(change).content.decode()
        )

    def test_a_refusal_stays_in_the_dialog(self, staff_client, review):
        response = staff_client.post(
            self._url("answer_review", review),
            {
                "_form_submitted": "on",
                "text": "Call 2101234567",
                "language": "en",
            },
        )
        assert "HX-Redirect" not in response
        [refusal] = response.context["form"].errors["text"]
        assert refusal == (
            "The answer has an email address, or a number that can be a "
            'phone: "2101234567". Everybody reads it on the product page, '
            "so take it out."
        )
        assert not ReviewAnswer.objects.exists()

    def test_not_offered_where_it_cannot_apply(
        self, staff_client, owner, product
    ):
        review = _review(owner, product, ReviewStatus.NEW)
        for name in ("answer_review", "remove_answer"):
            assert staff_client.get(self._url(name, review)).status_code == 403

    def test_the_wish_and_the_stamp_are_read_only(self):
        model_admin = site._registry[ProductReview]
        assert {"notify_on_answer", "answer_notified_at"} <= set(
            model_admin.readonly_fields
        )
