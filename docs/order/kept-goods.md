# Order system: the customer kept the goods of an order that closed unpaid

> Part of [Order / Payment / Shipping / Notification System](index.md), which maps every topic to its file
> and says which file holds each § number used here.

## 7.4 (continued) The sale that turned out real

An order paid on delivery closes unpaid when it is returned or canceled before
its cash is known ([§5.6](replaced-parcel.md), row 12). The courier's money can
come days later, because the customer has the goods and paid for them: the
second parcel was the one refused, or a parcel was reported back too early. The
close credited the whole receipt and took the sale out of the turnover, and
until #1488 nothing put them back.

**One staff step does**, "The customer kept the goods" on the order's page
(`order.lifecycle.kept_goods.customer_kept_the_goods`), in one transaction under
the order's lock: the documents, the turnover, the payment, the status and the
stock agree, or nothing changed. It is a person's word. No courier's report
takes this step by itself. `manage.py repair_early_returns`, run by hand, takes it for
the orders that were returned while their parcel could still be delivered
([§5.6](replaced-parcel.md)).

### When it is offered

An order that closed unpaid (`Order.closed_unpaid_at`) and holds cash a courier
collected for it: the courier takes the money only as it hands the goods over.
Refused, with the reason said, while:

| # | The order | Why |
|---|---|---|
| R1 | holds none of that cash: never collected, or all of it paid back | nothing says that the goods were sold |
| R2 | has a refund whose result is not known, or a dispute | what the sale was worth is not known yet |
| R3 | has a return receipt (10.2) in force | the store declared to AADE that the goods came back. If that was wrong, cancel it in myDATA first |
| R4 | has a receipt set aside to be canceled in myDATA (`Invoice.cancel_requested_at`) | AADE has not answered whether the receipt stands |
| R5 | was put back already | done once: a second press changes nothing |

### The documents

"The first receipt" is the one the order had when it closed.

| # | The first receipt | What AADE gets | The customer gets | In force after it |
|---|---|---|---|---|
| D1 | registered, and credited by the close | a new receipt (11.1) without movement, for what the first one's settlement credited; the first receipt and its credit stay | the new receipt by email | the new one |
| D2 | registered, and partly credited before the close too | the same: a new receipt for what is left of the sale | the new receipt | the new one |
| D3 | registered, with no credit in force: the store issues by hand and had not issued it yet, or canceled it in myDATA as never used | nothing | nothing: they have the receipt | the first |
| D4 | not registered yet: myDATA did not answer, or refused it | the first receipt, when it is sent again; no credit follows | that receipt, once registered | the first |
| D5 | canceled in myDATA: the order was canceled before the pickup, and the parcel left all the same | a new receipt without movement, for the whole sale | the new receipt | the new one |
| D6 | none, in a store whose receipts the platform issues | a receipt without movement | the receipt | the new one |
| D7 | none, because the store issues outside the platform, or the customer asked for an invoice | nothing: the note tells staff to issue the document themselves | what the store issues | none |

A store that issues by hand (`MYDATA_AUTO_SUBMIT` off) issues the new receipt
with "Issue receipt (myDATA)", as any.

### What the new receipt is for

It is for the consideration the store keeps, as every receipt is
([§7.4](fiscal-mydata.md): what was given back before a receipt nets it).

| # | Since the sale | New receipt, for a sale of 124 | Staff read in the dialog |
|---|---|---|---|
| V1 | 124 in cash, nothing given back | 124 | the amount |
| V2 | 124 in cash, 24 of it paid back after the close | 100 | the amount |
| V3 | 84 in cash and 40 by gift card, nothing given back | 124: a gift card is payment | the amount |
| V4 | 84 in cash and 40 by gift card, the 40 given back at the return | 84 | that the customer has the goods and the 40: it is not taken from the card again |
| V5 | 114 in cash after 10 off for points, the points given back | 114: points are a discount, on no receipt | that the customer has the goods and the points |
| V6 | 20 of the lines refunded and credited before the close, 104 credited by it | 104 | the amount |

### The turnover

The report keeps its rule that a past month never moves
([turnover-report.md](../turnover-report.md)). `Order.sale_restored_at` is the
moment of the step; `closed_unpaid_at` stays as it was.

| # | The order | Month the parcel left | Month it closed | Month of the step |
|---|---|---|---|---|
| T1 | shipped, then returned | + the sale | - the sale | + the sale, less what was given back up to now |
| T2 | the same, all in one month | the sale once: + - + | | |
| T3 | canceled before it was marked as shipped | nothing | nothing | + the sale (it is shipped now), less what was given back |
| T4 | any, with a refund after the step | | | - that refund, in its own month, credited on the receipt in force |

The new receipt is dated the day of the step, so myDATA and the report have it
in one month, and "Receipts and months" names no difference.

### The order and the customer

| | From RETURNED | From CANCELED |
|---|---|---|
| Status | DELIVERED, then COMPLETED once nothing of the payment went back | the same, and it counts as shipped now |
| Payment | COMPLETED, or PARTIALLY_REFUNDED (V2, V4) | the same |
| Stock | units staff had put back are taken off again | the units the cancel put back are taken off again |
| Points | earned, as for any completed order | the same |
| Coupon | its use counted all along | its use counts again |
| Emails | the new receipt only: no "delivered", weeks late | the same |
| Review request | as for any delivery, from the day of the step | the same |
| Worklist | leaves "Closed orders to refund" | the same |

Stock never goes below zero: when the shelf has fewer units than are to be taken
off, it goes to zero and the stock log says how many were asked for.

### Why, from the texts

Read on 27 December 2026.

- **The kept goods owe a receipt.** ν.4308/2014 art. 12 par. 7: «Η οντότητα που
  πωλεί αγαθά ή υπηρεσίες σε ιδιώτες καταναλωτές έχει την ευθύνη να διασφαλίζει
  ότι εκδίδεται στοιχείο λιανικής πώλησης ή εναλλακτικά τιμολόγιο, για κάθε
  σχετική πώληση» ([text](https://www.lawspot.gr/nomikes-plirofories/nomothesia/n-4308-2014/arthro-12-nomos-4308-2014-ekdidomena-stoiheia-gia-lianiki)).
- **The credit described a return that never was.** Art. 12 par. 4 has one issued
  «στην περίπτωση εκπτώσεων ή επιστροφών», and the VAT code (ν.5144/2024) art. 24
  par. 5(β) takes money given back out of the taxable amount «σε περίπτωση ολικής
  ή μερικής ακύρωσης της παράδοσης αγαθών»
  ([text](https://www.aade.gr/sites/default/files/2024-10/kodikas_fpa.pdf)). The
  delivery was not canceled.
- **It is not canceled at AADE once the customer has it.** AADE's handbook of
  questions and answers 2025, p. 179, question 24, on the canceling document:
  «Εκδίδεται στην περίπτωση που δεν έχει γίνει χρήση του παραστατικού πώλησης,
  δηλαδή δεν έχει παραδοθεί αυτό στον αντισυμβαλλόμενο»
  ([text](https://www.aade.gr/sites/default/files/2025-06/egxeiridio_erotiseis_apantiseis_forologias_2025.pdf)).
  The platform emails a credit as soon as AADE registers it, so it was used.
- **A credit followed by a new document is AADE's own way** to replace one.
  The same handbook, p. 183, question 38: «η αυτόματα εκδιδόμενη απόδειξη εσόδου
  αντικαθίσταται με πιστωτικό στοιχείο λιανικής πώλησης και απευθείας εκδίδεται το
  υπόψη τιμολόγιο». **Our reading:** the case there is another one (fuel sold to a
  business); no text we found names a credit issued for a return that did not happen.
- **The new receipt declares no movement.** Α.1123/2024 annex ΙΙ par. 7.3, as
  replaced by Α.1233/2026, has the receipt with movement indication issued «στις
  διακινήσεις αποθεμάτων», and par. 1.1 has it issued «πριν την έναρξη αυτής». The
  goods moved once, under the first receipt, and nothing moves now. Art. 5 par. 4
  names the other kind: «εφόσον τα παραστατικά αξίας εκδοθούν σε χρόνο διάφορο από
  την έκδοση των Δελτίων Αποστολής (ήτοι χωρίς ένδειξη διακίνησης αποθεμάτων)»
  ([texts, compared](https://www.taxheaven.gr/news/75033/tropopoihsh-apofashs-gia-to-pshfiako-deltio-apostolhs-deite-analytika-ti-allazei)).
  AADE also refuses a past `dispatchDate` (error 280). A credit corrects the value
  of the first receipt and does not undo its movement, so that one stays declared.
  In D5 it was canceled as well: the movement then stands on no document, which
  nothing issued now can mend, and the order's note says so.
- **The day.** A receipt carries the day it is issued. Art. 13(α) gives a delivery
  made by a third party «μέχρι το τέλος του επόμενου μήνα από την παράδοση»; later
  than that it is late, and still owed.
- **VAT.** The tax belongs to the day the parcel left (ν.5144/2024 art. 21 par. 1),
  and the first receipt declared it there. The credit took it off in its own month
  and the new receipt puts it back in its own. In one VAT period the two cancel out.
  In two, the period of the credit was declared too low: **our reading** is that its
  VAT return is amended, which the store does, so the order's note gives the number
  and the day of the credit and says so.
