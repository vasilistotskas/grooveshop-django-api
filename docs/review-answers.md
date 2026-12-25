# The store's answer to a review

A store answers a customer's review once, in public. The answer stands under the
review with the store's name and the date. `src/product/models/review_answer.py`
holds the model, `src/product/review_answers.py` every write, `src/product/admin/review.py`
the admin's two buttons. The code wins over this page.

## Writing one

`answer_review(user, review_id, text=..., language=...)` writes the answer or changes
the one the review has; `remove_answer(user, review_id)` takes it off. Both lock the
review, so two staff members never leave two answers. The admin calls them, and an AI
app's confirmed proposal is to call the same ones.

- Only an **approved** review is answered (`review_not_approved`): the answer needs no
  approval of its own and is public at once. Removing one works on any review.
- The text is plain, at most `ANSWER_MAX_LENGTH` (1000) characters, line breaks kept.
  `clean_answer` refuses, each with its own code: nothing that shows (`answer_empty`),
  a longer one (`answer_too_long`), an email address or a phone number
  (`answer_has_contact_details`, the check erasure uses) and a link
  (`answer_has_link`, `core.utils.links.first_link`: a scheme, `www.`, or a bare host
  such as `example.gr`). An English sentence typed without a space after its full stop
  reads as a host; the refusal quotes it. No check finds a name or an order's details:
  the form tells staff to leave them out.
- The answer has one language, the one it was written in (`language`), so a page in
  another language can mark it.
- The same text again writes nothing. A changed text sets `edited_at`.

## History

Every write, change and removal leaves a `HistoricalReviewAnswer` row with the text and
the staff member (a platform account's id). The review's admin page lists them. Rows older
than a year go with every other history (`core.tasks.clear_old_history_task`). The
staff member is never served by the API.

The history goes with the review, whoever deletes it (`forget_answers_of_deleted_review`
in `src/product/signals.py`): an answer can name the customer, so an erased account
leaves nothing of the thread behind ([`gdpr-erasure.md`](gdpr-erasure.md)).

## Who reads it

- Shoppers, as `answer` on a review (`{text, language, storeName, createdAt, editedAt}`),
  `null` while there is none or the review is not approved (`ProductReview.public_answer`).
  A review its customer changes waits for approval again, and its answer with it.
- Its customer, in their own list of reviews, by the same rule.
- AI apps, as `answer` and `answeredAt` of the staff list of reviews, whatever the
  review's status, and on the page of a proposal to approve or reject a review.

The fields are optional in `schema.yml`, so a storefront that shows answers still works
with a Django release that has none.

A change purges the storefront's `products` surface, as a change of the review does.

An answer never changes what the store says of the review itself. Whether the customer
bought the product is only ever `isVerifiedPurchase`.

## Telling the customer

`notifyOnAnswer` on the review is the customer's own choice: off unless they turn it on,
writable by nobody else (staff who send it are ignored) and served to nobody else (`null`).
Changing it alone does not send the review back for approval.

The first answer to such a review queues `product.tasks.send_review_answer_notice`, which
writes one in-app notification and sends `product.review_answered`, in the customer's
language, and stamps `ProductReview.answer_notified_at`. A review is told of once: an edit,
or an answer removed and written again, tells nobody. The task reads everything again, so
an answer removed, a review rejected, a wish taken back or an account closed in between is
not told.

The email is a marketing type with basis `consent`, because only those can be declined: the
customer can also stop it in their email preferences or with its unsubscribe link, and the
store can switch it off. The in-app notification follows only the choice on the review.

The notification carries no `notificationType`: the storefront parses that list as closed,
so a new value would fail its whole list of notifications until a storefront that knows it is
live (`api-contract/README.md`). Its link opens the account's reviews, or the product's where
the store has `ACCOUNT_REVIEWS_ENABLED` off.
