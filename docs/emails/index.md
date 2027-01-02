# Emails

Every email the platform sends goes through one pipeline: one catalogue of email types, one function
that sends them, and the switch or opt-out that stops one. This page says which of the email files to
read before you change something.

That covers the order, shipping, product, gift card, B2B, contact, account, cart, operational alert
and allauth (account, MFA, social sign-in) emails, and the platform's own mail (billing notices, the
staff password reset, the notice of a changed second factor, the health and backup alerts). See
"Registered types" in [`types.md`](types.md). Recorded golden files keep each email's output stable
(see "Tests" in [`delivery.md`](delivery.md)).

The code is in `src/emails/`, with the test helpers in `tests/utils/emails.py` and
`tests/utils/golden.py`. The code wins over these pages.

## Which file to read

| File | Read it before changing |
|---|---|
| [`types.md`](types.md) | What the pipeline is made of, how an email type is declared, the list of registered types |
| [`sending.md`](sending.md) | `send_email`: attachments, language, sender, colours, the gates, the store's switch and admin pages, the preview, the opt-out and unsubscribe endpoint, `EMAIL_HASH_KEY`, headers, allauth mail |
| [`topics.md`](topics.md) | Mail sent by topic (`EmailType.by_topic`) and newsletter consent: subscription states and events, what may be mailed, lifting a refusal |
| [`delivery.md`](delivery.md) | Transports and Resend, guarding the switch, failures, `EmailLog`, the Resend webhook, retention, tests |
| [`suppression.md`](suppression.md) | Suppression holds and lifting them, the store's own inboxes, the send test |

A file under `docs/` may hold at most 40,000 characters (`tests/unit/test_doc_references.py`). Split one
that nears the limit on a subject, and add a row here.
