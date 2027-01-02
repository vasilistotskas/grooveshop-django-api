# Emails: marketing sent by topic, and newsletter consent

Marketing mail sent by topic is consented to through a subscription to a topic, not through a switch
of its own. Read this before changing who may be mailed a campaign, the newsletter form, or a
subscription's states.

A type with `EmailType.by_topic` works like this (the campaign type is the one that is):

- Its `Recipient` names the subscription the mail is for (`TopicSubscription`: the row's uuid and its
  topic). `send_email` refuses one that does not, except a staff test, which belongs to no
  subscription.
- It is no switch on the account page (`offered_types` leaves it out), so it is not counted when
  `marketing_opted_out_at` is cleared. That flag follows the account page's switches.

## Unsubscribing from a topic

The header's one-click URL and the page's first button end the topic for the mailbox:

- the named row;
- the topic's rows of the account the address belonged to when the mail was sent;
- every row of the topic that writes to the same address, because a guest's row and an account's get
  one mail.

So it still works after the named row was merged into another, or the account changed its address. It
records no `EmailOptOut`, so the other topics stay, and `opt_out` refuses the type. Repeating it, or
using it for a subscription that is gone, answers `200`.

## Subscribing again after "stop all"

A new consent wins over an earlier refusal, for the topics of a campaign category
(`SubscriptionTopic.CAMPAIGN_CATEGORIES`: marketing, newsletter, promotional, product) only:

- The newsletter form and the account treat an ACTIVE row whose address refused these types as not
  subscribed. The form sends a new confirmation link, at most one in ten minutes.
- The confirmation click (`confirm_subscription`), or a topic that needs none, lifts the refusal for
  these types only. Every other type stays refused.
- A link sent before the refusal confirms the subscription but lifts nothing.
- The refusal is kept per type, so lifting it frees every topic. Therefore the mailbox's other ACTIVE
  subscriptions end with it, except the account and system topics. Each is taken up again on its own.

Every path that creates a subscription goes through `subscribe_account` or the newsletter form, so a
topic that requires confirmation never turns ACTIVE without the click, and a subscription keeps its
topic. `confirm_subscription` re-reads the row under its lock, after the account's and the opt-outs', so
an unsubscribe that committed first is never overwritten.

## States and events

A row of `UserSubscription` is one mailbox on one topic.

**A campaign may be mailed only** to a row that is all of these:

- ACTIVE;
- confirmed by the link mailed to it, where its topic requires confirmation (`confirmed_at` set);
- on an address with no refusal for the mail (`optout.is_opted_out`) and no suppression;
- on an active topic of a campaign category.

`newsletter.audience` is the one place that reads all of these, right before each batch is sent. The
confirmation mail and the "already subscribed" notice are not marketing. They answer a request, so
they go out whatever the address refused.

"Unconfirmed" is an ACTIVE row of a topic that requires confirmation with no `confirmed_at`. No
campaign goes to it, and asking to subscribe again asks it to confirm (`needs_asking`), as for a
refused one.

### What each event does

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
| Account verifies a guest row's address | - | merged (below) | merged (below) | merged (below) |
| Account deleted (erasure) | - | deleted | deleted | deleted |

- **Merging** (`claim_guest_subscriptions`): a mailbox has one row per topic and account. Which of two
  rows stays:

  | The two rows | Stays |
  |---|---|
  | One ACTIVE, one UNSUBSCRIBED | The later decision: the confirmation (the first sign-up, for a topic that needs none) or the unsubscribe |
  | Both ACTIVE | The confirmed one |
  | Any other pair | An ACTIVE row, else the account's |

  A row kept in place of a guest's takes its uuid, so the links mailed for the guest's row still work.
- A refusal said again replaces its row and is dated again, so a link sent between the two lifts
  nothing.
- A complaint about a campaign, or its hard bounce, also records the refusal and suppression that any
  other mail's would, and reaches every row of the topic that writes to that mailbox
  (`newsletter.outcomes`).
- "Refusal" is `EmailOptOut("*")`. It outlives every row, the account's deletion included.
- "Lifts a refusal" is the rule of [Subscribing again after "stop all"](#subscribing-again-after-stop-all).
- A suppression is lifted only where [`suppression.md`](suppression.md) says. A new consent does not lift it.
- A guest's PENDING row is deleted 30 days after its last link
  (`purge_unconfirmed_guest_subscriptions`).
