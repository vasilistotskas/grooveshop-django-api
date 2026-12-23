# Telling a guest of their consent to checkout reminders

Part of the checkout reminder
([`emails-and-notifications.md`](emails-and-notifications.md) §6.8). Source:
`src/cart/consent_notice.py`; the email type `cart.reminder_consent_notice` is in
`src/cart/emails.py`.

A guest agrees to the reminders by a box at the checkout, and nobody checked the
address they typed. So before any reminder the store writes to it that this
consent was given, when, on which store's checkout, for what, how many reminders
can follow and until when, with one link that withdraws it (the reminder's own
unsubscribe) and one to the privacy policy. It names no product and is no
marketing, so it goes out although the address refused the mail sent without
consent.

## When it leaves

The hourly run (`order.tasks.send_checkout_abandonment_emails`) sends it
`CHECKOUT_REMINDER_NOTICE_AFTER_MINUTES` (30) after the guest was last at the
checkout, so between 30 and 90 minutes after: whoever orders within minutes never
gets it. It is not sent once no reminder could follow it any more, nor while the
cart holds nothing to order.

## The reminder waits

A guest gets no reminder until `CHECKOUT_REMINDER_AFTER_NOTICE_HOURS` (12) hourly
runs after the one that really sent that email (`checkout_reminder.may_be_reminded`).
The wait is counted from the start of that run (`CheckoutVisit.informed_at`) and to
the nearest run (`HALF_A_RUN`): a send takes seconds and a run starts seconds early
or late, and a wait measured to the second took a thirteenth run.

The step is not spent meanwhile. In hours after the guest was last at the checkout,
whatever the minute they left at (`test_reminder_consent_hours.py` measures it):

| The store's list | First reminder | Second |
|---|---|---|
| `[1, 24]` | 12.5 to 13.5 | 24 to 25 |
| `[1, 14]` | 12.5 to 13.5 | 14 to 15 |
| `[1, 3, 6]` | 12.5 to 13.5, the 6-hour one | none |

Only the first waits, so two can leave an hour or two apart, as with `[1, 14]`. 14 is
the earliest second step that always leaves two: an earlier one can be due when the
first may go, and of the steps due the latest goes out alone. The catch-up time and
how long the address is kept do not grow.

The Authority's directive names no wait: 12 hours is the platform's choice, a night
to read the email in. Both waits are platform settings (`src/settings/domain.py`),
not the store's.

## What it promises holds

The email says how many reminders can follow and how many days after the last visit
to the checkout the last one can. So the visit keeps the steps it was written with
(`CheckoutVisit.told_hours`), and a guest gets only the steps that are in that list
and in the store's list now (`checkout_reminder.steps_for`): a store that makes its
list longer reaches the guests it tells afterwards, one that makes it shorter
reaches everybody. They get each step once: a visit more than a day after a
reminder, which starts a new sequence for an account, ends a told guest's consent
instead, also when they ordered elsewhere since. The box ticked again is a new
consent, told of again.

The address goes at the end the email gave, too: after the last of those steps, and
otherwise by the hourly purge (`checkout_reminder.forget_told_guests`), whatever
the store's list is by then.

The steps are written with the claim, before the email leaves, and only once per
consent: another attempt may be the second copy of an email that arrived, so it says
the same. When none of them is in the store's list any more, no further attempt is
made. They are cleared wherever `informed_at` is. A guest who needs no such email
(below) was promised nothing, and follows the store's list.

## Once per consent

- `CheckoutVisit.informed_at` is written once the email was sent, never before,
  because a reminder rests on it. The claim is an advisory lock on the cart, held
  across the send: a second worker waits, then finds the visit stamped.
- Another attempt is the same delivery (`notice_log.delivery_for`), so an email
  whose worker died after the log's row and before the stamp is not sent twice. One
  whose worker died between the mail server's acceptance and the log's row is sent
  again over SMTP; Resend drops the second copy by the delivery's id, as for the
  reminder (§6.8, Once).
- The recipient is read again as the email leaves, so an order placed after the
  claim stops it.
- A reminder leaves only for the address and the consent its step was claimed for
  (`DueReminder.stands`): one given in between has not been told.
- Another address is a new consent and is told of it. So is a box ticked more than a
  day after the last reminder (`checkout_reminder.remind_guest`), whether or not the
  first consent was taken back. The same box ticked again before that is not.

A failure leaves the consent untold, and the next hourly run tries again. Only a
refusal of the address itself (`core.retry.is_recipient_refused`) deletes it, as does
a suppression: a store whose own credentials or sender are refused, or whose request
Resend refuses, says nothing about its guests. The reminders follow the same rule. No
reminder goes out untold.

The run sends the reminders first and these emails after them: a reminder's time
runs out, while one of these only leaves an hour later, so however many are slow,
the reminders are reached. The task's time limit (`SoftTimeLimitExceeded`) ends the
run in both loops instead of counting as one cart's failure. The reminder it
interrupts gets its step back, and the next run is its next attempt. A refusal of the
store's own credentials ends the run too, with one line in the log: every other email
would fail the same way, and a wrong login repeated can lock the mail account.

## When it did not arrive after all

The provider can take the email and report later that it was not delivered. Only the
log row hears of it, so before a guest's first reminder every run asks it
(`notice_log.status_of`):

- sent or delivered: the reminder may leave once the wait is over;
- delayed, a passing bounce included: it waits;
- failed, or anything else: `informed_at` is cleared and the guest is told again, as a
  new delivery, by the rules above (a permanent bounce or a complaint has put a hold on
  the address, which is then deleted);
- no row: it counts as told. The visit is stamped only once the email was taken, and
  the log keeps a row for a day at least (`EMAIL_LOG_RETENTION_DAYS`), in which a
  failure is reported. Telling the guest again would be a second copy.

## An email that told the address already

A guest who comes back finds an empty address field, so the storefront takes the
consent back (`DELETE`) and asks for a new tick. The same address is not told again
when an email reached it (the log says sent or delivered) in the last
`CHECKOUT_REMINDER_NOTICE_COUNTS_DAYS` (7), since it last ordered, and counted the
very steps the store has now. Its owner knows and could withdraw: whoever did gets
neither, for an opt-out outlives the tick. The visit then takes that email's time and
steps, at the first run that would have told it, so a first step of an hour can leave
one run later.

Nothing is kept for this after a `DELETE`, and the policy's section on the reminders
says that the log is read for it (`legal/checkout_reminders.html`). The log holds the address's keyed hash and
the time anyway, and the id of the delivery is made of that hash, the steps and a
number, so the steps are recomputed, not stored. A number is used again only for an attempt the
provider never took: for one it took and failed later it may answer that it has the
message, which reads as sent. An email that counted other steps, a
longer list included, does not match and does not count: the address is told again.

A week is one purchase being decided. Later the tick is another occasion, and the
email said that the address would be deleted by then. One email can count for two
carts, so a reminder that left for one of them ends the other's consent, also when the
address ordered in between (`_spend_guest_sequence`).

## Who gets none

- An address no reminder could reach: it withdrew, refused every marketing email,
  is suppressed for marketing, had its sequence, ordered, or the store switched the
  reminders off. It is not kept.
- An address that confirmed a newsletter of the store
  (`user.services.subscription.has_confirmed_newsletter`): it proved that it is
  theirs, and is reminded at the store's hours, however often it was told before. A
  subscription made from an account names no address of its own, and the account's
  may have changed since, so a guest at that address is told.
- An account holder, whose reminder rests on a purchase.
- An address that got `CHECKOUT_REMINDER_NOTICES_PER_ADDRESS` (3) of them in
  `GUEST_SEQUENCE_REST` (30 days), counted in the email log since it last ordered:
  somebody else may be typing it into carts. It is not kept. A store that keeps its
  log for less (`EMAIL_LOG_RETENTION_DAYS` under 30, default 90) weakens the limit to
  what the log still holds, which that setting's text says. The email an attempt is
  made for again is not one of the three.

## Withdrawing it

The link in the body and the mail program's own unsubscribe button do the same: the
type names the reminder in `EmailType.unsubscribes_from`, so its
`List-Unsubscribe` and `List-Unsubscribe-Post` headers are the reminder's one-click
ones, with the same token as the link ([`sending.md`](../emails/sending.md),
Headers).

## Never alone

The type is `required`, so staff cannot switch it off while the reminders go on,
and its gate (`cart.emails.RemindersGate`) is
`cart.reminder_switch.reminders_are_sent`, so it stops with them.

**The rollout.** A worker of the release before this email knows nothing of it and
reminds a guest without it. So the first store switches the reminders on only after
the rollout of the release that brings it has finished.

## The law behind the email

The Authority's Directive 2/2011 (ΦΕΚ Β΄ 889/19.5.2011), art. 4(2)(a), to be followed
«κατ' ελάχιστο [...] σε όλες τις περιπτώσεις που ο συνδρομητής ή χρήστης δηλώνει τη
συγκατάθεσή του για την αποστολή μηνυμάτων ηλεκτρονικού ταχυδρομείου»: a first email
says that the consent was given and offers «ένας εύκολος τρόπος ανάκλησης της
συγκατάθεσής του», names its purpose and its origin, and links to the privacy text.
Art. 4(2)(b)(δδ) asks for no new confirmation of an address already confirmed. Read
on 2026-12-23 ([the
text](https://www.dsanet.gr/Epikairothta/Nomologia/odapd2_2011.htm)); the Authority
still lists it.

## The law behind the reminders

Read at the source on 2026-12-22.

- **Consent, for a guest.** Law 3471/2006 art. 11(1), as Law 3917/2011 art. 16
  amended it: «Η χρησιμοποίηση αυτόματων συστημάτων κλήσης, ιδίως με χρήση
  συσκευών τηλεομοιοτυπίας (φαξ) ή ηλεκτρονικού ταχυδρομείου, [...] για σκοπούς
  απευθείας εμπορικής προώθησης προϊόντων ή υπηρεσιών και για κάθε είδους
  διαφημιστικούς σκοπούς, επιτρέπεται μόνο αν ο συνδρομητής συγκατατεθεί εκ των
  προτέρων ρητώς.» ([the Authority's consolidated text](https://www.dpa.gr/sites/default/files/2019-09/%CE%9D3471_06.PDF))
- **No consent, for a customer.** Art. 11(3), as Law 4070/2012 art. 172(1)
  replaced it (ΦΕΚ Α΄ 82/10.4.2012): «Τα στοιχεία επαφής ηλεκτρονικού ταχυδρομείου
  που αποκτήθηκαν νομίμως, στο πλαίσιο της πώλησης προϊόντων ή υπηρεσιών ή άλλης
  συναλλαγής, μπορούν να χρησιμοποιούνται για την απευθείας προώθηση παρόμοιων
  προϊόντων ή υπηρεσιών του προμηθευτή ή για την εξυπηρέτηση παρόμοιων σκοπών,
  ακόμη και όταν ο αποδέκτης του μηνύματος δεν έχει δώσει εκ των προτέρων τη
  συγκατάθεσή του, υπό την προϋπόθεση ότι του παρέχεται κατά τρόπο σαφή και
  ευδιάκριτο η δυνατότητα να αντιτάσσεται, με εύκολο τρόπο και δωρεάν, στη συλλογή
  και χρησιμοποίηση των ηλεκτρονικών του στοιχείων, και αυτό κατά τη συλλογή των
  στοιχείων επαφής, καθώς και σε κάθε μήνυμα, σε περίπτωση που ο χρήστης αρχικά δεν
  είχε διαφωνήσει σε αυτή τη χρήση.» Two chances to object, then: as the address
  is collected, and in every message. Copies of the law from before 2012 name only
  the second. Directive 2002/58/EC art. 13(2) asks for both too: "at the time of
  their collection and on the occasion of each message".
- **No second basis for a customer.** Where art. 13(2) of the Directive applies,
  "the conditions for lawful processing laid down in Article 6(1) of that
  regulation are not applicable" (CJEU, C-654/23, 13 November 2025, point 2 of the
  operative part), so the policy names no GDPR basis there.
- **The proof.** GDPR art. 7(1): "Where processing is based on consent, the
  controller shall be able to demonstrate that the data subject has consented".
  The Authority's Directive 2/2011, art. 2(2), keeps the statement of consent for
  as long as the messages are sent and at most six months after they stop («πάντως
  όχι περισσότερο από έξι μήνες»); `GUEST_SEQUENCE_REST` is 30 days.
- **Withdrawal and duration.** GDPR art. 7(3): "It shall be as easy to withdraw as
  to give consent", and art. 13(2)(a) and (c): the policy states "the period for
  which the personal data will be stored" and the right to withdraw consent.
