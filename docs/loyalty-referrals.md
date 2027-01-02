# Referral rewards

A customer invites a friend with a link. When the friend's first order completes, both earn points. Read
this before you change `process_order_points`, `reverse_order_points` or what an account's deletion leaves.

The rest of the loyalty programme is in `grooveshop-docs/src/dev/flows/loyalty.md`.

| File | What it does |
|---|---|
| `src/loyalty/referrals.py` | The whole rule |
| `src/loyalty/models/referral.py` | Three tables: code, referral, reward |
| `src/loyalty/descriptions.py` | The sentences of the points transactions |
| `src/user/kept_signup.py` | Keeps the code until a sign-up's address is proven |
| `src/user/services/mailbox_proof.py` | Replaces the referral of an account another session proves |

## Settings

| Setting | Default | What it sets |
|---|---|---|
| `LOYALTY_REFERRAL_REFERRER_POINTS` | 0 | What the customer earns for a friend |
| `LOYALTY_REFERRAL_FRIEND_POINTS` | 0 | What the friend earns |
| `LOYALTY_REFERRAL_MAX_FRIENDS` | 20 | How many friends one customer is rewarded for |

A save takes whole numbers from 0 to 2,147,483,647, what the column holds
(`loyalty.setting_validators.validate_referral_setting`).

**Referrals run only while the loyalty programme is on and the friend's points are above 0**
(`referrals.current_terms`, the one rule the code, the signup and the payment ask). Otherwise they are off,
whatever the referrer's amount: the endpoint answers 404 (`referral_off`, or the feature gate's own), no
code is made, no signup is recorded and nothing is paid.

The friend's points decide because the storefront keeps the code of the link before the visitor chose any
cookies. That is defensible for a reward the visitor asked for and gets, not for one that only the referrer
would get.

The three settings are public (`GET /api/v1/settings/public`), so a page can state the terms. They are
served as the store set them, so a client shows an invitation, or keeps a code, only while the `loyalty`
feature is on and `loyaltyReferralFriendPoints` is above 0.

## From the link to the points

### 1. The code

`GET /api/v1/loyalty/referral` gives the signed-in customer:

- `code`: ten random characters, made the first time and never changed;
- `shareUrl`: the sign-up page with the code as `?ref=`;
- `rewardedFriends` and `pointsEarned`: only what they still have, not what was taken back.

It never says who the friends are, or how many signed up without ordering.

### 2. The sign-up

The storefront keeps the code until the account is made and its address proven. It sends it as the
`X-Referral-Code` header with every request that can do either (paths under `/_allauth/app/v1/`, all
`POST`):

| Request | What happens |
|---|---|
| `auth/signup`, `auth/webauthn/signup`, `auth/provider/token`, `auth/provider/signup` | Kept with the sign-up until its code is entered (`user.kept_signup`), then read on `user_signed_up` (`loyalty.signals.record_referral_at_signup`) |
| `auth/email/verify`, `auth/code/confirm`, `auth/password/reset` | Read only for an account another session proves (below) |

`referrals.record_from_request` is the one reader. A code nobody has, or the account's own, is ignored, and
a failure is logged: neither stops the sign-up. The answer is the same with a code or without, a taken
address included.

### 3. One referral per friend

A friend has one `Referral` row, never changed, with one exception. An account with no proven address whose
address another session proves (`user.services.mailbox_proof`) has its sign-up's row deleted, because
somebody else may have made it. The code the proving request carries takes its place; without one, nobody
invited them. Every account a sign-up makes has a proven address, so this concerns older accounts.

### 4. The reward

`process_order_points` runs when an order completes and calls `referrals.settle`.

- The decision is one `ReferralReward` row, written in the transaction that writes the points.
- Its `referral` column is unique, so the database refuses a second payment.
- The points are `BONUS` transactions. They add no XP and do not expire, like the new-customer bonus.

### 5. Which order is judged

The order judged is the friend's earliest completed one (`referrals._first_order`), not the one whose task
runs first, so two orders completing together lead to one answer.

| The order | Result |
|---|---|
| Refunded before the reward was given, in part or in full | Passed over: pays nothing, decides nothing. The friend's next order can pay |
| The same, but it also lost a card dispute | Refuses the referral |
| A passed-over order whose refund later fails (`order_refund_reversed`) | Judged then |
| Refunded in part after the reward was given | Nothing changes |

### 6. The refund

When the order's money is returned in full, by refunds or a lost card dispute, `referrals.take_back` takes
both rewards back.

- It follows `LOYALTY_REFUND_ALLOWS_NEGATIVE_BALANCE`: with that setting off, it takes only what each
  account still has.
- The `ReferralReward` row keeps what was really taken (`referrer_points_taken_back`,
  `friend_points_taken_back`).
- The referrer's points are taken back even when the friend has deleted their account.
- The referral stays decided, so buying again pays no second reward.

If that full refund later fails at Stripe, the failed-refund note and alert email list the points taken from
each person. The platform team adds them again by hand (the action is a superuser's), and only when the
customer keeps the goods and is not paid back.

## Why a reward is not paid

The decision is final, and staff read it under Loyalty, Friend referrals.

| Reason | When |
|---|---|
| `EXISTING_CUSTOMER` | The person had ordered before the sign-up, or completed a first order outside this account |
| `SAME_EMAIL` | The order, or a verified address of the friend, uses an address of the referrer |
| `SAME_ADDRESS` | The order went to an address the referrer saved or ordered to |
| `FRIENDS_ADDRESS` | The order went to the address of an order that already paid for another friend of the same referrer. Neither side is paid |
| `UNVERIFIED_EMAIL` | The friend has no verified address |
| `ORDER_REFUNDED` | The order was charged back, in full or in part, before the points were given |
| `WHOLESALE_ORDER` | A wholesale order, while `B2B_LOYALTY_ENABLED` is off |
| `REFERRER_GONE` | The referrer deleted their account |
| `REFERRER_LIMIT` | The referrer reached `LOYALTY_REFERRAL_MAX_FRIENDS`. The friend is still paid |

### What makes a new customer

A new customer is a person, not an account. The history read is that of the account, of its verified
addresses and of the order's own email, guest orders and other accounts' orders included.

- A guest's orders that joined the account (`order.guest_claim`) keep the date they were placed, so they
  count as history.
- A canceled order is no purchase.

### How addresses are compared

An address is compared by country, postcode, street and number, whatever the case, the accents or the
alphabet ("Ερμού 12", "Ermou 12"). It is compared with the referrer's saved addresses, the home deliveries
of their orders, and the order that paid for each other friend, a reward taken back included. Nothing else
is compared: not a name, a phone or a card.

- The floor and the flat are left out, so two friends in one building count as one address.
- An address with a "+" in its email is another mailbox.
- An address without a house number is not compared (a dash, a 0 or nothing in the number field, and none
  at the end of the street). A rural postcode covers several villages, so two strangers would lose the
  reward for good. The city does not help, because everyone in the village writes the same one.
- A pickup point or a locker is nobody's address, because neighbours share one.
- The order of a friend who deleted their account no longer holds an address to compare.

### Why the limit exists

A new email address costs nothing. An invented friend still needs a completed order, but not an address of
its own when the order goes to a locker or to an address without a house number.

- The limit bounds the referrer's points only. Nothing caps how many friends earn the friend's points, one
  completed order each.
- It is counted under the referrer's row lock.
- A place is free again only when every point of its reward came back, the referrer's and the friend's.
  Points that were spent, or went with a deleted account, were given for good.

## What the other person never sees

- Neither transaction names the order (`reference_order` is empty): the referrer reads their own
  transactions, and the order is the friend's.
- Deleting an account empties its side of the `Referral` row and deletes its code. The row stays, so a later
  refund still takes the points back and the reward still counts towards the limit.
- The data export gives each person their own side: their code, that they were invited, and what inviting
  earned them.

## Transaction texts

A row's `description` is stored in English and served by `GET /api/v1/loyalty/transactions` in the language
of the request, old rows included. `src/loyalty/descriptions.py` holds every sentence, for the writers and
for the reader that recognises them. A reason staff typed is served as typed.
