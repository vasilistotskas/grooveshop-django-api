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
suppression. Whatever sends one reads all of these right before sending. The
confirmation mail and the "already subscribed" notice are not marketing: they
answer a request and go out whatever the address refused.

| Event | No row | PENDING | ACTIVE | UNSUBSCRIBED or BOUNCED |
|---|---|---|---|---|
| Newsletter form | PENDING; confirmation mail | stays; a new link after ten minutes | stays; notice. With a refusal of a campaign topic: PENDING; confirmation mail | PENDING; confirmation mail |
| Account subscribes, topic needs the click | PENDING; confirmation mail | stays; no mail | stays. With a refusal of a campaign topic: PENDING; confirmation mail | PENDING; confirmation mail |
| Account subscribes, topic needs none | ACTIVE; lifts a refusal | stays; no mail | stays; lifts | ACTIVE; lifts |
| Confirmation click | refused | ACTIVE; lifts a refusal recorded before the link was sent, never a later one | refused | refused |
| Unsubscribe link of a topic's mail | nothing | UNSUBSCRIBED; its link is dead | UNSUBSCRIBED | UNSUBSCRIBED |
| Unsubscribe on the account page | refused | refused | UNSUBSCRIBED | refused |
| Account deletes the subscription (`DELETE`) | - | deleted | deleted | deleted |
| Staff deactivate | - | stays | UNSUBSCRIBED | stays |
| "Stop all" in any mail | refusal recorded | UNSUBSCRIBED; its link is dead | UNSUBSCRIBED | stays |
| Objection recorded by staff | refusal recorded | stays; its link confirms but lifts nothing | stays; gets no marketing | stays |
| Spam complaint | refusal and suppression | stays | stays; gets no marketing | stays |
| Hard bounce | suppression | stays | stays; gets nothing | stays |
| Staff resends the confirmation | - | a new link; the old one is dead | nothing | nothing |
| Account verifies its address, then changes it | - | follows the account | follows the account; its refusals go along | follows |
| Staff change an account's address | - | follows the account | follows the account | follows |
| Account opened on a guest's address | - | merged (below) | merged (below) | merged (below) |
| Account deleted (erasure) | - | deleted | deleted | deleted |

- **Merging** (`claim_guest_subscriptions`): a mailbox has one row per topic
  and account. Of an ACTIVE and an UNSUBSCRIBED one the later decision stays
  (the confirmation, or the sign-up for a topic that needs none, against the
  unsubscribe); otherwise an ACTIVE row wins, else the account's.
- "Refusal" is `EmailOptOut("*")`: it outlives every row, the account's
  deletion included.
- "Lifts a refusal" applies to the types sent by topic and to a topic of a
  campaign category only, and ends the mailbox's other ACTIVE campaign topics
  (see above).
- A suppression is lifted only where [`delivery.md`](delivery.md) says; a new
  consent does not lift it.
- A guest's PENDING row is deleted 30 days after its last link
  (`purge_unconfirmed_guest_subscriptions`).
