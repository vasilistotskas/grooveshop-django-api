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
  (`answer_has_contact_details`, `core.utils.redaction.first_contact_detail`, the
  patterns erasure uses) and a link (`answer_has_link`, `core.utils.links.first_link`:
  a scheme, `www.`, or a bare host such as `example.gr` or `μαγαζί.gr`). Both refusals
  quote what they found, because both can be wrong: an eight-digit order number can
  read as a Cypriot phone, an English sentence typed without a space after its full stop
  as a host. No check finds a name or an order's details: the form tells staff to leave
  them out.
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

Of a stop and a wish, the later one wins:

- **Turning `notifyOnAnswer` on lifts an earlier opt-out** of this email, for this type
  alone (`review_answers.renew_consent`, through `set_marketing_preferences`, the one writer
  that lifts for an account). A "stop all" stays for every other type. Only the change from off
  to on counts, so a client sends the field only when the customer changed the box: a page
  loaded before the wish ended would otherwise turn it on again by itself. A review that was
  told of already lifts nothing.
- **The customer's other reviews lose their wish then**, those not told of yet: they asked
  before they stopped the emails, and the lifted opt-out would free those too. **The in-app
  notification of those reviews goes as well**, although stopping the email never refused it:
  a review holds one wish for both, and sending less was chosen over an email they had
  stopped. Their answers still show in the account's reviews, and each can be asked for
  again.
- **An opt-out after the wish** stops the email and leaves the notification.
- A suppressed address (a bounce, a spam complaint) stays suppressed
  ([`delivery.md`](emails/delivery.md)).

A customer's edit locks their account and then all their reviews in id order
(`review_answers.lock_customer`), the order of the account erasure and of a bulk approval.

The notification carries no `notificationType`: the storefront parses that list as closed,
so a new value would fail its whole list of notifications until a storefront that knows it is
live (`api-contract/README.md`). Its link opens the account's reviews, or the product's where
the store has `ACCOUNT_REVIEWS_ENABLED` off.

## Rolling back below the release that added answers

A Django release without this feature knows nothing of the answers' table, so the database
refuses its delete of an answered review, and of the account that wrote one: the transaction
fails at its commit and changes nothing. The same holds for an old pod while the release
rolls out. That is on purpose: a delete by the database itself would leave the answer's
history, which can name the customer.

After rolling forward again, run each erasure that failed meanwhile once more. The customer
was already signed out and told their account is being deleted, so nobody will ask again:

1. In the platform admin's Task Results, filter by the task `delete_user_account` and the
   status `FAILURE`. The list shows the store of each; open the row for the account's id (the
   task's one argument). Rows are kept for `CELERY_RESULT_EXPIRES`.
2. In that store's schema (`manage.py tenant_command shell --schema=<store>`), run
   `user.tasks.delete_user_account_task.delay(<id>)`. An account that is already gone answers
   `already_deleted`.

A review that a customer or staff could not delete is simply deleted again.
