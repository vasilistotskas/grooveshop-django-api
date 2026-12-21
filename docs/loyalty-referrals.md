# Referral rewards

A customer invites a friend with a link. When the friend's first order
completes, both earn points. `src/loyalty/referrals.py` holds the rule,
`src/loyalty/models/referral.py` the three tables. The code wins over this
page. The rest of the loyalty programme is described in
`grooveshop-docs/src/dev/flows/loyalty.md`.

## Settings

| Setting | Default | What it sets |
|---|---|---|
| `LOYALTY_REFERRAL_REFERRER_POINTS` | 0 | what the customer earns for a friend |
| `LOYALTY_REFERRAL_FRIEND_POINTS` | 0 | what the friend earns |
| `LOYALTY_REFERRAL_MAX_FRIENDS` | 20 | how many friends one customer is rewarded for |

With both amounts 0, or the loyalty programme off, referrals are off: the
endpoint answers 404 (`referral_off`, or the feature gate's own), no code is
made, no signup is recorded and nothing is paid. The three are public settings
(`GET /api/v1/settings/public`), so a page can state the terms to a visitor.

`validate_referral_setting` (`src/loyalty/setting_validators.py`) is not named
by the settings yet: a validator ships one release before its path is attached
(`docs/store-features.md`). Until then a negative amount reads as off.

## From the link to the points

1. **The code.** `GET /api/v1/loyalty/referral` gives the signed-in customer
   their `code` (made the first time, ten random characters, never changed),
   a `shareUrl` that carries it as `?ref=`, and what it has earned:
   `rewardedFriends` and `pointsEarned`. Never who the friends are, and never
   how many signed up without ordering.
2. **The signup.** The storefront keeps the code until the account is made and
   sends it as the `X-Referral-Code` header with the request that makes it:
   `auth/signup`, the `POST` of `auth/webauthn/signup`, `auth/provider/token`
   and `auth/provider/signup`. `loyalty.signals.record_referral_at_signup` reads
   it on allauth's `user_signed_up`. A code nobody has is ignored, and a failure
   is logged: neither stops the signup. The answer is the same with a code or
   without, a taken address included.
3. **Once.** A friend has one `Referral` row, never changed. When the owner of an
   address takes over an account somebody else opened with it
   (`user.services.mailbox_proof`), the row is deleted: the owner did not choose
   that code.
4. **The reward.** `process_order_points` runs when an order completes and calls
   `referrals.settle`. The decision is one `ReferralReward` row, written in the
   transaction that writes the points. Its `referral` column is unique, so the
   database refuses a second payment. The points are `BONUS` transactions.
   They add no XP and do not expire, like the new-customer bonus.
5. **The refund.** When the order's money is returned in full,
   `reverse_order_points` takes the friend's points back with the order's own,
   and `referrals.take_back` takes the referrer's, both under
   `LOYALTY_REFUND_ALLOWS_NEGATIVE_BALANCE`. The referrer's are taken back even
   when the friend has deleted their account since.

The order judged is the earliest completed one, not the one whose task happens
to run first, so two orders completing together lead to one answer.

## Why a reward is not paid

The decision is final and staff read it under Loyalty, Friend referrals.

| Reason | When |
|---|---|
| `EXISTING_CUSTOMER` | the person had ordered before the signup, or completed a first order outside this account |
| `SAME_EMAIL` | the order, or a verified address of the friend, uses an address of the referrer |
| `SAME_ADDRESS` | the order went to an address the referrer saved or ordered to |
| `UNVERIFIED_EMAIL` | the friend has no verified address |
| `ORDER_REFUNDED` | the order was refunded, in full or in part, before the points were given |
| `WHOLESALE_ORDER` | a wholesale order, while `B2B_LOYALTY_ENABLED` is off |
| `REFERRER_GONE` | the referrer deleted their account |
| `REFERRER_LIMIT` | the referrer reached `LOYALTY_REFERRAL_MAX_FRIENDS`; the friend is still paid |

- **A new customer is a person, not an account.** The history read is that of the
  account and of its verified addresses and the order's own email, guest orders
  and other accounts' orders included. A guest's orders that joined the account
  (`order.guest_claim`) keep the date they were placed, so they count as history. A
  canceled order is no purchase.
- **An address is compared by country, postcode, street and number**, whatever the
  case, the accents or the alphabet ("Ερμού 12", "Ermou 12"). The floor and the
  flat are left out: they are free to change without the parcel going elsewhere.
- **A locker is nobody's address.** Neighbours share one, so an order collected
  from a pickup point is not compared.
- **The limit** is there because a new address costs nothing: each invented
  friend still needs an order that completes and is not refunded, but nothing
  else bounds how many. It counts rewards that still stand, under the referrer's
  row lock.

## What the other person never sees

- The referrer's transaction names no order (`reference_order` is empty), since a
  customer reads their own transactions.
- Deleting an account empties its side of the `Referral` row and deletes its code.
  The row stays, so a later refund still takes the points back and the reward
  still counts towards the limit.
- The data export gives each person their own side: their code, that they were
  invited, what inviting earned them.
