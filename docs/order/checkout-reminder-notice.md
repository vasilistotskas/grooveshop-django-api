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

A guest gets no reminder until `CHECKOUT_REMINDER_AFTER_NOTICE_HOURS` (12) after
that email was really sent (`checkout_reminder.may_be_reminded`). The step is not
spent meanwhile: with `[1, 24]` a guest's reminders leave about 13 and 24 hours
after the checkout, and with `[1, 3, 6]` the 6-hour one alone does. The catch-up
time and how long the address is kept do not grow.

The Authority's directive names no wait: 12 hours is the platform's choice, a night
to read the email in. Both waits are platform settings (`src/settings/domain.py`),
not the store's.

## Once per consent

- `CheckoutVisit.informed_at` is written when the email was sent, never before,
  because a reminder rests on it. The claim is an advisory lock on the cart, held
  across the send: a second worker waits, then finds the visit stamped.
- Another attempt is the same delivery (`ConsentNotice.delivery_ref`), so an email
  whose worker died before the stamp is not sent twice.
- The recipient is read again as the email leaves, so an order placed after the
  claim stops it.
- Another address, or a tick after a withdrawal, is a new consent and is told
  again. The same box ticked again is not.

A failure another attempt may cure leaves the consent untold, and the next hourly
run tries again. A refused or suppressed address is deleted. No reminder goes out
in either case.

## Who gets none

- An address no reminder could reach: it withdrew, refused every marketing email,
  is suppressed for marketing, had its sequence, ordered, or the store switched the
  reminders off. It is not kept.
- An address that confirmed a newsletter of the store
  (`user.services.subscription.has_confirmed_newsletter`): it proved that it is
  theirs, and is reminded at the store's hours.
- An account holder, whose reminder rests on a purchase.
- An address that got `CHECKOUT_REMINDER_NOTICES_PER_ADDRESS` (3) of them in
  `GUEST_SEQUENCE_REST` (30 days), counted in the email log since it last ordered:
  somebody else may be typing it into carts. It is not kept.

## Never alone

The type is `required`, so staff cannot switch it off while the reminders go on,
and its gate (`cart.emails.RemindersGate`) is
`cart.reminder_switch.reminders_are_sent`, so it stops with them.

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
