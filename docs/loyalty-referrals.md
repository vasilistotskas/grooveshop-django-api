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

Referrals run only while the loyalty programme is on **and the friend's points
are above 0** (`referrals.current_terms`, the one rule the code, the signup and
the payment ask). Else they are off, whatever the referrer's amount: the endpoint
answers 404 (`referral_off`, or the feature gate's own), no code is made, no
signup is recorded and nothing is paid. The friend's points decide because the
storefront keeps the code of the link before the visitor chose any cookies, which
is defensible for a reward the visitor asked for and gets, not for one that only
the referrer would.

The three are public settings (`GET /api/v1/settings/public`), so a page can state
the terms to a visitor. They are served as the store set them: a client shows an
invitation, or keeps a code, only while the `loyalty` feature is on and
`loyaltyReferralFriendPoints` is above 0.

A save takes whole numbers from 0 to 2,147,483,647, what the column holds
(`loyalty.setting_validators.validate_referral_setting`).

## From the link to the points

1. **The code.** `GET /api/v1/loyalty/referral` gives the signed-in customer
   their `code` (made the first time, ten random characters, never changed),
   a `shareUrl` that carries it as `?ref=`, and what it has earned:
   `rewardedFriends` and `pointsEarned`. Never who the friends are, and never
   how many signed up without ordering.
2. **The signup.** The storefront keeps the code until the account is made and
   its address proven, and sends it as the `X-Referral-Code` header with every
   request that can do either (the paths are under `/_allauth/app/v1/`):
   - the sign-up: `POST` of `auth/signup`, `auth/webauthn/signup`,
     `auth/provider/token` and `auth/provider/signup`. It is kept with the sign-up
     until its code is entered (`user.kept_signup`) and read on allauth's
     `user_signed_up` (`loyalty.signals.record_referral_at_signup`);
   - proving the address: `POST` of `auth/email/verify`, `auth/code/confirm`
     and `auth/password/reset`, read only in the case of step 3.

   `referrals.record_from_request` is the one reader. A code nobody has is ignored, and a failure
   is logged: neither stops the signup. The answer is the same with a code or
   without, a taken address included.
3. **Once.** A friend has one `Referral` row, never changed. The exception is an
   account with no proven address whose address another session proves
   (`user.services.mailbox_proof`): the row of the signup is deleted, because
   somebody else may have made it, and the code the proving request carries takes
   its place; without a code in that request nobody invited them. Every account a
   sign-up makes has a proven address, so this is about accounts from before.
4. **The reward.** `process_order_points` runs when an order completes and calls
   `referrals.settle`. The decision is one `ReferralReward` row, written in the
   transaction that writes the points. Its `referral` column is unique, so the
   database refuses a second payment. The points are `BONUS` transactions.
   They add no XP and do not expire, like the new-customer bonus.
5. **The refund.** When the order's money is returned in full, by refunds or a
   lost card dispute, `referrals.take_back` takes both rewards back under
   `LOYALTY_REFUND_ALLOWS_NEGATIVE_BALANCE`: with that setting off, only what each
   account still has. The `ReferralReward` row keeps what was really taken
   (`referrer_points_taken_back`, `friend_points_taken_back`). The referrer's are
   taken back even when the friend has deleted their account since.

The order judged is the earliest completed one (`referrals._first_order`), not the
one whose task happens to run first, so two orders completing together lead to one
answer. **One that was refunded before the reward was given, in part or in full, is
passed over**: it pays nothing and decides nothing, and the next order of the friend can
pay. Not one that also lost a card dispute: it refuses the referral. If that refund fails later (`order_refund_reversed`), the order is judged then. What
goes back in part after the reward was given changes nothing; all of it takes the reward
back, for good: the referral stays decided, so buying again pays no second one.
If that full refund later fails at Stripe, the failed-refund note and alert
email list the points that were taken back from each person. The platform team
adds them again by hand (the action is a superuser's), and only when the
customer keeps the goods and is not paid back.

## What a transaction says

A row's `description` is stored in English and served by
`GET /api/v1/loyalty/transactions` in the language of the request, old rows
included: `src/loyalty/descriptions.py` holds every sentence, for the writers and
for the reader that recognises them. A reason staff typed is served as typed.

## Why a reward is not paid

The decision is final and staff read it under Loyalty, Friend referrals.

| Reason | When |
|---|---|
| `EXISTING_CUSTOMER` | the person had ordered before the signup, or completed a first order outside this account |
| `SAME_EMAIL` | the order, or a verified address of the friend, uses an address of the referrer |
| `SAME_ADDRESS` | the order went to an address the referrer saved or ordered to |
| `FRIENDS_ADDRESS` | the order went to the address of an order that already paid for another friend of the same referrer; neither side is paid |
| `UNVERIFIED_EMAIL` | the friend has no verified address |
| `ORDER_REFUNDED` | the order was charged back, in full or in part, before the points were given (or refunded, in a decision from before refunded orders were passed over) |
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
  flat are left out: they are free to change without the parcel going elsewhere,
  so two friends in one building count as one address. It is compared with the
  referrer's saved addresses and the home deliveries of their orders, and with
  the order that paid for each other friend of theirs, a reward taken back
  included. Nothing else is compared: not a name, a phone or a card, and an
  address with a "+" in it is another mailbox. The order of a friend who
  deleted their account no longer holds an address to compare.
- **An address without a house number is not compared** (a dash, a 0 or nothing in
  the number field, and none at the end of the street). It names a street or a
  whole village, and a rural postcode covers several, so two strangers would lose
  the reward for good. The city does not help: everyone in the village writes the
  same one.
- **A locker is nobody's address.** Neighbours share one, so orders collected from
  a pickup point are never compared, not even two from the same locker.
- **The limit** is there because a new email address costs nothing: an invented
  friend still needs a completed order, but not an address of its own when the
  order goes to a locker or to an address without a house number. It bounds the
  referrer's points only: there, nothing caps how many friends earn the friend's
  points, one completed order each. It is counted under the referrer's row lock. A place is free
  again only when every point of its reward came back, the referrer's and the
  friend's; points that were spent, or went with a deleted account, were given for
  good.

## What the other person never sees

- Neither transaction names the order (`reference_order` is empty): the referrer
  reads their own transactions, and the order is the friend's.
- Deleting an account empties its side of the `Referral` row and deletes its code.
  The row stays, so a later refund still takes the points back and the reward
  still counts towards the limit.
- The data export gives each person their own side: their code, that they were
  invited, what inviting earned them.
