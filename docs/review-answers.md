# The store's answer to a review

A store answers a customer's review once, in public. The answer stands under the review with the store's
name and the date. Read this before you add another way to write an answer, or change who sees one or who
is told of it.

| File | What it does |
|---|---|
| `src/product/models/review_answer.py` | The model `ReviewAnswer` and `ANSWER_MAX_LENGTH` |
| `src/product/review_answers.py` | Every write, its checks, and the customer's consent |
| `src/product/admin/review.py` | The admin's Answer and Remove the answer actions |
| `src/product/tasks.py` | `send_review_answer_notice`, which tells the customer |
| `src/product/signals.py` | Deletes an answer's history with its review |

## Write or remove an answer

- `answer_review(user, review_id, text=..., language=...)` writes the answer, or changes the existing one.
- `remove_answer(user, review_id)` takes it off. It works on a review of any status.

Call these and nothing else, so that the checks, the history and the cache purge happen. Both lock the
review, so two staff members never leave two answers.

## What an answer may hold

Only an approved review is answered (`review_not_approved`). The answer needs no approval of its own and
is public at once.

The text is plain, keeps its line breaks and has at most 1000 characters. `clean_answer` refuses it with
one of these codes:

| Code | Refused because |
|---|---|
| `answer_empty` | Nothing in it shows: only spaces, line breaks or invisible characters |
| `answer_too_long` | It is longer than `ANSWER_MAX_LENGTH` |
| `answer_has_contact_details` | It has an email address or a phone number (`core.utils.redaction.first_contact_detail`, the patterns erasure uses) |
| `answer_has_link` | It has a link: a scheme, `www.` or a bare host such as `example.gr` or `μαγαζί.gr` (`core.utils.links.first_link`) |

The last two messages quote what was found, because both checks can be wrong. An eight-digit order number
can read as a Cypriot phone number. A missing space after a full stop can read as a host.

- No check finds a name or an order's details. The admin form tells staff to leave them out.
- An answer has one `language`, so a page in another language can mark it.
- Writing the same text in the same language again changes nothing. A changed answer sets `edited_at`.

## History

- Every write, change and removal leaves a `HistoricalReviewAnswer` row with the text and the platform
  staff member's id. The review's admin page lists them.
- The API never serves the staff member.
- `core.tasks.clear_old_history_task` deletes rows older than a year, as it does all history.
- Deleting a review deletes its answer's history (`forget_answers_of_deleted_review`). An answer can name
  the customer, so an erased account leaves nothing of the thread ([gdpr-erasure.md](gdpr-erasure.md)).

## Who reads an answer

| Reader | What they get |
|---|---|
| Shoppers | `answer` on a review: `{text, language, storeName, createdAt, editedAt}` |
| The customer, in their own list of reviews | The same |
| The customer's data export | The answer to each of their reviews |
| AI apps, staff list of reviews | `answer` and `answeredAt`, whatever the review's status |
| AI apps, page of a proposal to approve or reject a review | The answer, if there is one |

- Shoppers get `null` while there is no answer or the review is not approved
  (`ProductReview.public_answer`). A review its customer changes waits for approval again, and its answer
  waits with it.
- `answer` and `notifyOnAnswer` are optional in `schema.yml`, so a storefront that shows them still works
  with a Django release that does not send them.
- A change to an answer purges the storefront's `products` cache surface.
- An answer never changes what the store says of the review. Only `isVerifiedPurchase` says whether the
  customer bought the product.

## Tell the customer

`notifyOnAnswer` on the review is the customer's own choice. It is off by default, and only the customer
can set it: what staff send is ignored. Only the customer reads it; others get `null`. Changing it alone
does not send the review back for approval.

The first answer to such a review queues `product.tasks.send_review_answer_notice`. The task:

1. Reads everything again. It tells nobody if the answer was removed, the review is no longer approved, the
   customer turned the wish off or closed the account, or the store's reviews feature is off.
2. Writes one in-app notification.
3. Sends the `product.review_answered` email in the customer's language.
4. Stamps `ProductReview.answer_notified_at`.

A review is told of once. An edit, or an answer removed and written again, tells nobody.

The notification carries no `notificationType`: the storefront parses that list as closed, so a new value
fails its whole list of notifications ([API contract](../api-contract/README.md)). Its link opens the
account's reviews, or the product's reviews where the store has `ACCOUNT_REVIEWS_ENABLED` off.

## The customer's stop and wish

The email is a marketing type with basis `consent`, because only those can be declined. So the customer
can stop it in their email preferences or with its unsubscribe link, and the store can switch it off. The
in-app notification follows only the choice on the review.

Of a stop and a wish, the later one wins:

| Later action | Effect |
|---|---|
| The customer turns `notifyOnAnswer` on | Lifts an earlier opt-out of this email type alone (`review_answers.renew_consent`, through `set_marketing_preferences`, the one writer that lifts for an account). A "stop all" stays for every other type. |
| The customer opts out after the wish | The email stops; the in-app notification still comes |

- Only a change from off to on counts. So a client sends `notifyOnAnswer` only when the customer changed
  the box: an old page would otherwise turn it on again by itself.
- A review already told of lifts nothing.
- A suppressed address (a bounce, a spam complaint) stays suppressed ([delivery.md](emails/delivery.md)).

Lifting an opt-out turns `notifyOnAnswer` off on the customer's other reviews that were not told of yet.
They asked before they stopped the emails, and the lifted opt-out would free those too.

- Those reviews lose their in-app notification as well, because a review has one wish for both.
- Their answers still show in the account's reviews, and the customer can ask for each one again.

A customer's edit locks their account and then all their reviews in id order
(`review_answers.lock_customer`). Account erasure and bulk approval use the same order, so they do not
deadlock.

## A release without answers

A Django release from before answers does not know their table. The database refuses its delete of an
answered review, or of the account that wrote one: the transaction fails at commit and changes nothing.
This is deliberate, because a delete by the database itself would leave the answer's history behind.
