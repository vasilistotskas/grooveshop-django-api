# Emails: marketing sent by topic, and newsletter consent

A type with `EmailType.by_topic` is consented to through a topic subscription
(`UserSubscription`), not through a switch of its own:

- Its `Recipient` names the subscription the mail is for
  (`TopicSubscription`: the row's uuid and its topic). `send_email` refuses one
  that does not, except a staff test, which belongs to no subscription.
- Its unsubscribe (the header's one-click URL and the page's first button)
  ends that topic for the mailbox: the named row, the rows of the topic of the
  account the address belonged to when the mail was sent, and every row of the
  topic that writes to the same address (a guest's and an account's get one
  mail). So it still works after the named row was merged into another, or
  after an account changed its address. It records no `EmailOptOut`, so the
  other topics stay, and `opt_out` refuses the type. Repeating it, or a
  subscription that is gone, answers `200`.
- It is no switch on the account page (`offered_types` leaves it out).
- Subscribing again wins over an earlier "stop all". For a topic of a
  campaign category (`SubscriptionTopic.CAMPAIGN_CATEGORIES`: marketing,
  newsletter, promotional, product) the newsletter form and the account treat
  an ACTIVE row whose address refused these types as not subscribed (the form
  sends a new confirmation link, at most one in ten minutes), and the
  confirmation click (`confirm_subscription`), or a topic that needs none,
  lifts the refusal for these types only. Every other type stays refused. A
  link sent before the refusal confirms the subscription but lifts nothing.
  Every path that creates a subscription goes through `subscribe_account` or
  the newsletter form, so a topic that requires confirmation never turns ACTIVE
  without the click, and a subscription keeps its topic.
  The refusal is kept per type, so lifting it would free every topic the
  mailbox was on: its other ACTIVE subscriptions, all but the account and
  system topics, end with it, and each is taken up again on its own.
- `confirm_subscription` re-reads the row under its lock, after the account's
  and the opt-outs': an unsubscribe that committed first is never overwritten.
- A type sent by topic is not counted when `marketing_opted_out_at` is
  cleared: the flag follows the switches of the account page, and a topic's
  consent is each subscription's.
- A refusal is lifted for the types sent by topic that exist at the time of
  the click. While none is registered nothing is lifted, and a person who
  confirmed then is asked again once one is.

## States and events

What a topic subscription (`UserSubscription`) becomes on each event, and
what may be mailed after it. A row is one mailbox on one topic.

**A campaign may be mailed only** to an ACTIVE row, confirmed by the link
mailed to it where its topic requires confirmation (`confirmed_at` is set),
whose address has no refusal for the mail (`optout.is_opted_out`) and no
suppression, on an active topic of a campaign category. `newsletter.audience`
is the one place that reads all of these, right before each batch is sent. The
confirmation mail and the "already subscribed" notice are not marketing: they
answer a request and go out whatever the address refused.

"Unconfirmed" is an ACTIVE row of a topic that requires confirmation with no
`confirmed_at`: no campaign goes to it, and asking to subscribe again asks it
to confirm (`needs_asking`), as for a refused one.

| Event | No row | PENDING | ACTIVE | UNSUBSCRIBED or BOUNCED |
|---|---|---|---|---|
| Newsletter form | PENDING; confirmation mail | stays; a new link after ten minutes | stays; notice. Refused or unconfirmed: PENDING; confirmation mail | PENDING; confirmation mail |
| Account subscribes, topic needs the click | PENDING; confirmation mail | stays; no mail | stays. Refused or unconfirmed: PENDING; confirmation mail | PENDING; confirmation mail |
| Sign-up joins the default account and system topics | ACTIVE, or PENDING where the topic needs the click | - | - | - |
| The mail server refuses the confirmation or the notice for good | - | BOUNCED | BOUNCED | stays |
| Account subscribes, topic needs none | ACTIVE; lifts a refusal | stays; no mail | stays; lifts | ACTIVE; lifts |
| Confirmation click | refused | ACTIVE; lifts a refusal recorded before the link was sent, never a later one | refused | refused |
| Unsubscribe link of a topic's mail | nothing | UNSUBSCRIBED; its link is dead | UNSUBSCRIBED | UNSUBSCRIBED |
| Unsubscribe on the account page | refused | refused | UNSUBSCRIBED, with the topic's guest row of the same mailbox | refused |
| Account deletes the subscription (`DELETE`) | - | deleted | deleted; the topic's guest row of the same mailbox: UNSUBSCRIBED | deleted |
| Staff deactivate | - | stays | UNSUBSCRIBED | stays |
| "Stop all" in any mail | refusal recorded | UNSUBSCRIBED; its link is dead | UNSUBSCRIBED | stays |
| Objection recorded by staff | refusal recorded | stays; its link confirms but lifts nothing | stays; gets no marketing | stays |
| Spam complaint about any other mail | refusal and suppression | stays | stays; gets no marketing | stays |
| Hard bounce of any other mail | suppression | stays | stays; gets nothing | stays |
| Spam complaint about a campaign on the topic | - | UNSUBSCRIBED; its link is dead | UNSUBSCRIBED | stays |
| Hard bounce of a campaign on the topic | - | BOUNCED | BOUNCED | stays |
| Staff resends the confirmation | - | a new link; the old one is dead. Nothing for an address that stopped all | nothing | nothing |
| Account verifies its address, then changes it | - | follows the account | follows the account; its refusals go along | follows |
| Account's address changes unproven (staff, a sign-up's correction) | - | a new link to the new address; the old one is dead. No mail where the new address refused the topic's mail | a topic that needs the click: PENDING, a new link to the new address, no mail where it refused. Else follows | follows |
| Topic: an account or system one is made a campaign one | - | refused while it has subscribers | refused while it has subscribers | refused while it has subscribers |
| Topic: "requires confirmation" unticked | - | stays | refused while a row is unconfirmed | stays |
| Topic deactivated | - | stays | stays; nothing is sent for it | stays |
| Topic deleted | - | deleted | deleted | deleted |
| Account opened on a guest's address | - | merged (below) | merged (below) | merged (below) |
| Account deleted (erasure) | - | deleted | deleted | deleted |

- **Merging** (`claim_guest_subscriptions`): a mailbox has one row per topic
  and account. Of an ACTIVE and an UNSUBSCRIBED one the later decision stays
  (the confirmation, or for a topic that needs none the first sign-up, against
  the unsubscribe); of two ACTIVE ones the confirmed one; otherwise an ACTIVE
  row wins, else the account's. A row kept in place of a guest's takes its
  uuid, so the links mailed for the guest's row still reach it.
- A refusal said again replaces its row, so it is dated again: a link sent
  between the two lifts nothing.
- A complaint about a campaign, or its hard bounce, also writes the refusal
  and the suppression of any other mail's, and reaches every row of the topic
  that writes to that mailbox (`newsletter.outcomes`).
- "Refusal" is `EmailOptOut("*")`: it outlives every row, the account's
  deletion included.
- "Lifts a refusal" applies to the types sent by topic and to a topic of a
  campaign category only, and ends the mailbox's other ACTIVE campaign topics
  (see above).
- A suppression is lifted only where [`delivery.md`](delivery.md) says; a new
  consent does not lift it.
- A guest's PENDING row is deleted 30 days after its last link
  (`purge_unconfirmed_guest_subscriptions`).
