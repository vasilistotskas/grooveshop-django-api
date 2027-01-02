# Order system: the customer kept the goods of an order whose sale was undone

> Part of [Order / Payment / Shipping / Notification System](index.md), which maps every topic to its file
> and says which file holds each § number used here.

## 7.4 (continued) The sale that turned out real

An order paid on delivery closes unpaid when it is returned or canceled before
its cash is known ([§5.6](replaced-parcel.md), row 12). The courier's money can
come days later, because the customer has the goods and paid for them: the
second parcel was the one refused, or a parcel was reported back too early. The
close credited the whole receipt and took the sale out of the turnover, and
until #1488 nothing put them back.

An order that was paid, online for one, can come to the same: all of it went back,
staff sent the order for cash, and the courier collected it ([§5.6](replaced-parcel.md),
row 13a). Its refund took the sale out, and the cash does not sell it again by
itself (#1563). The same step takes it, by [its own table](#when-what-was-paid-had-all-gone-back).

**One staff step does**, "The customer kept the goods" on the order's page
(`order.lifecycle.kept_goods.customer_kept_the_goods`), in one transaction under
the order's lock: the documents, the turnover, the payment, the status and the
stock agree, or nothing changed. It is a person's word. No courier's report
takes this step by itself. `manage.py repair_early_returns`, run by hand, takes it for
the orders that were returned while their parcel could still be delivered
([§5.6](replaced-parcel.md)).

### When it is offered

An order whose sale was undone and that holds cash a courier collected for it: the
courier takes the money only as it hands the goods over. The sale was undone when the
order closed unpaid (`Order.closed_unpaid_at`), or when it had been paid and, before
that cash, everything had gone back, and it holds more than it is for
(`Overcharge.cash_after_all_went_back`). Only that cash counts. An online payment of the same order neither offers the
step nor is named as the courier's. Refused, with the reason said, while:

| # | The order | Why |
|---|---|---|
| R1 | holds none of that cash: never collected, or all of it paid back, whatever else it holds | nothing says that the goods were sold |
| R2 | has a refund whose result is not known, an open dispute, or a lost one whose goods nobody judged ("Settle chargeback (goods)") | what the sale was worth is not known yet |
| R3 | has a return receipt (10.2) that AADE holds, or may hold | the store declared to AADE that the goods came back. If that was wrong, cancel it in myDATA first |
| R4 | has a receipt set aside to be canceled in myDATA (`Invoice.cancel_requested_at`) | AADE has not answered whether the receipt stands |
| R5 | was put back already | done once: a second press changes nothing |
| R6 | has a close's credit that AADE may hold and has not answered for; or that one is registered and the credit of a refund before the close is not | what stands at AADE is not known: the platform asks again by itself. The refund's credit is sent again with "Issue credit documents (myDATA)"; a store without that button is not held up by it |
| R7 | has a document that is being sent or canceled in myDATA at this moment | what stands at AADE is not known until it answers |
| R8 | has units staff restocked that no refund by lines paid for, and nobody said how many came back (U3) | the shelf would be wrong either way |
| R9 | has a receipt or a credit whose cancel AADE has not answered (`mydata_cancel_unanswered_at`) | AADE may hold it canceled. With the close's credit canceled the first receipt is in force again, and a new one would stand beside it |

R6 is of an order that closed unpaid. For one whose payment went back, the documents
are judged by B5 and B6 [below](#when-what-was-paid-had-all-gone-back).

A question to AADE that has no answer is asked again by the platform while myDATA
is on (`retry_receipts_with_mydata`). In a store that switched it off nobody asks, so
the refusal of R6 and R9 says to switch it on until the order's history has the
answer: only AADE knows it. A cancel that myDATA does not show to the store for a
day is left to staff with a note, and the refusal of R9 points to it: staff press the
cancel again once myDATA shows the document, or say that it stands. R4 and R9 are the
question every act on a document asks ([who asks](fiscal-mydata.md)).

A return receipt that AADE refused, and so never held, does not refuse the step
(R3). The step closes it as canceled, never sent: its goods did not come back.

### The documents

"The first receipt" is the one the order had when it closed.

| # | The first receipt | What AADE gets | The customer gets | In force after it |
|---|---|---|---|---|
| D1 | registered, and credited by the close | a new receipt (11.1) without movement, for what the first one's settlement credited; the first receipt and its credit stay | the new receipt by email | the new one |
| D2 | registered, and partly credited before the close too | the same: a new receipt for what is left of the sale | the new receipt | the new one |
| D3 | registered, with no credit in force: the store issues by hand and had not issued it yet, or canceled it in myDATA as never used | nothing | nothing: they have the receipt | the first |
| D4 | not registered yet: myDATA did not answer, or refused it | the first receipt, when it is sent again, with the movement it had to declare: the goods left under it. One that can no longer declare it stops for staff, as without the step. No credit follows | that receipt, once registered | the first |
| D5 | canceled in myDATA: the order was canceled before the pickup, and the parcel left all the same | a new receipt without movement, for the whole sale | the new receipt | the new one |
| D6 | none, in a store whose receipts the platform issues | a receipt without movement | the receipt | the new one |
| D7 | none, because the store issues outside the platform, or the customer asked for an invoice | nothing: the note tells staff to issue the document themselves | what the store issues | none |
| D8 | registered, and the close's credit never was: AADE refused it, or it was never sent | nothing: the credit is withdrawn (closed as canceled, its number used) | nothing: they have the receipt, and only a registered credit is emailed | the first |

**A store that issues by hand** (`MYDATA_AUTO_SUBMIT` off) issues the new receipt
of D1, D2, D5 and D6 itself (`Document.NEW_BY_HAND`). The window, the message
after it and the order's note tell staff to press "Issue receipt (myDATA)".
Until a receipt is there the order is in the order list's "Refund books" filter,
"Sale without a receipt", and the dashboard counts it among the things to
do, with the sales whose receipt was canceled
([which orders](fiscal-receipt-canceled.md)). A sale put back whose receipt should
have gone out by itself and has no row is found the same way. One whose receipt AADE
refused is counted with the other refused receipts.

**A new receipt that is canceled in myDATA in its turn** (issued in error) leaves the
sale owing one: the order is on that list again, and "Issue receipt (myDATA)" sets the
canceled one aside, issues another and emails it, as for any order
([`fiscal-receipt-canceled.md`](fiscal-receipt-canceled.md)). Not when the whole sale was
paid back meanwhile: there is nothing left to document.

**The credit of a receipt that another took the place of is never canceled in
myDATA**: the first receipt would stand again beside the new one. The button and
the task both refuse and say why (`order.accounting.cancel_claim`). The two acts
exclude each other through the document's claim: a cancel, and the send of a
credit, holds it across its call to AADE, and the step refuses while it is held
(R7). A cancel that starts during the step waits for the order's row, and then finds
the receipt replaced. What the claim cannot cover is an answer that never came: that
stays on the document (R9, [CancelInvoice](fiscal-mydata.md)).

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
| V7 | 124 in cash; before or after it another payment that came after the close, by card or an earlier courier's cash, given back or lost to a dispute, in whole or in part | 124, less what was paid back of the cash: the cash paid for the goods, and the card payment for none. What is left of it is too much | the amount |

**V5 ends as V4 does**: PARTIALLY_REFUNDED and COMPLETED, and no new points are
earned (`loyalty.services.reversal_due`). The points were part of the price, and
they went back. An order whose stored value had gone back before its cash came is
recorded the same way (`LedgerEntries.mark_paid`), so one state has one meaning:
the store does not hold all that the order was worth.

### The units on the shelf

Only what the customer kept leaves the shelf. Per order line:

| # | The units were put back | What the step does |
|---|---|---|
| U1 | by the cancel, which puts back all of them before any parcel returns | takes them all off. Only of an order that is CANCELED: a restock from before `StockLog.order_item` names no line either, and is counted by its line below |
| U2 | by staff, and a refund by lines paid for as many of that line | leaves them: the customer sent those back, and got their price |
| U3 | by staff, beyond what a refund by lines paid for | asks: the window has one number per line, "how many of these came back to you?", empty until staff answer. The rest is taken off. A caller that gives no answer is refused (R8) |

U3 asks whether or not money went back. The goods come first and the refund follows,
so a unit with no refund yet may have come back as well, and a bare amount (cash, gift
card or points) names no line.

What came back stays the line's restocked count (`OrderItem.refunded_quantity`),
and the line cannot be restocked for it a second time. A withdrawal statement that
counted more units as restocked than came back is lowered with it
(`OrderWithdrawalItem.restocked`).

### The turnover

The report keeps its rule that a past month never moves
([turnover-report.md](../turnover-report.md)). `Order.sale_restored_at` is the
moment of the step; `closed_unpaid_at` stays as it was.

| # | The order | Month the parcel left | Month it closed | Month of the step |
|---|---|---|---|---|
| T1 | shipped, then returned | + the sale | - the sale | + the sale, less what was given back up to now |
| T2 | the same, all in one month | the sale once: + - + | | |
| T3 | canceled before it was marked as shipped | nothing | nothing | + the sale (it is shipped now), less what was given back |
| T3a | T3, with cash or a gift card given back in a month before the step | nothing in that month | nothing | as T3: it counts with the sale |
| T4 | any, with a refund after the step | | | - that refund, in its own month, credited on the receipt in force |

The new receipt is dated the day of the step, so myDATA and the report have it
in one month. What "Receipts and months" names
([turnover-report.md](../turnover-report.md)):

| # | The first receipt and its credit | The sale put back |
|---|---|---|
| M1 (T1) | as before the step: the receipt with the day the parcel left, the credit with the day the order closed | nothing, when the new receipt is of the same month |
| M2 (T3) | as before the step: both only in myDATA, since no parcel had left under them, and they cancel out. The step changes no list of a past month | the same |
| M3 (D3, D4) | the first receipt stands, from an earlier month or not registered yet | "a receipt from an earlier month", or "none", in the month of the step, worth the receipt less what was credited on it until then |
| M4 (by hand) | as M1 or M2 | the new receipt is of a later month than the step, or is not issued yet: "from a later month, or none", worth what the store kept |

In M3 the month the order closed keeps a difference that no list names: the
report took the sale off and no document did, as for every return without a
credit document.

### The order and the customer

| | From RETURNED | From CANCELED |
|---|---|---|
| Status | DELIVERED, and COMPLETED at once: it is paid ([§3](state-machines.md)) | the same, and it counts as shipped now |
| Payment | COMPLETED, or PARTIALLY_REFUNDED (V2, V4, V5) | the same |
| Stock | units staff had put back and the customer kept are taken off again (U2, U3) | the units the cancel put back are taken off again (U1) |
| Points | earned, unless part of the payment went back (V2, V4, V5) | the same |
| Coupon | its use counted all along | its use counts again, and the shop's offer lists drop a coupon that reaches its limit with it |
| Emails | the new receipt only: no "delivered", weeks late | the same |
| Review request | as for any delivery, from the day of the step | the same |
| Worklist | leaves "Closed orders to refund" | the same |

Stock never goes below zero: when the shelf has fewer units than are to be taken
off, it goes to zero and the stock log says how many were asked for. The cost of
the units is charged for all of them all the same
([profit-report.md](../profit-report.md)): they were sold, whatever the shelf
still held.

### When what was paid had all gone back

The order never closed unpaid, so no close credited its receipt: each refund did. What
paid the sale before, and what gave it back, stay in the books of the months they were
in, marked as sold again (`CreditAllocation.sold_again_at`): from the step on they say
nothing of the order's sale, so the new receipt is not issued net of them, the same
lines can be refunded again, and the payment reads COMPLETED. An example of 124 euros:

| # | The order | What the step does |
|---|---|---|
| B1 | refunded before it had a receipt | a receipt for 124; the sale counts again in the month of the step; COMPLETED, paid, and off "Orders paid twice" |
| B2 | its receipt was credited by the refunds, in full | a new receipt for 124 beside it, as D1; the first and its credits stay |
| B3 | 24 of the cash was paid back before the step | a receipt for 100, PARTIALLY_REFUNDED, as V2 |
| B4 | 84 by card and 40 by gift card, all given back | a receipt for 84, as V4: the customer has the 40 and the goods |
| B5 | the same, the 40 not given back, with a receipt | refused: the first receipt still stands for the 40, and a new one would document them twice. The store issues a receipt for the 84 that were credited itself, and the order stays on the list. Known limit |
| B6 | a refund whose credit is not registered, or not issued | refused: "Issue credit documents (myDATA)" first |
| B7 | a receipt that no credit was issued on, every refund after it (a store that issues by hand) | the first receipt stands, as D3, and no credit follows |
| B8 | 24 of the card payment had gone back, the rest had not | not offered: the sale stands for the rest, and staff refund what is too much |
| B9 | the card payment is still held | not offered: the cash is a second payment |
| B10 | paid in cash, paid back, and another courier collected again | as B1 |
| B11 | the rest of the card payment was lost to a dispute | refused until staff say whether its goods came back ("Settle chargeback (goods)"). If they did, as B1, and as B3 when some of the cash was paid back before they said so |
| B21 | B11, the customer had kept those goods, with a receipt | refused: the receipt stands for the goods of the dispute, whose payment the cash replaced. Only what was credited needs a receipt, which the store issues itself, never one for the whole cash. Known limit |
| B22 | the same without a receipt | a receipt for 124: the cash paid for the whole sale, and what the dispute took was of the payment before. A refund of the cash afterwards is credited on it, as B13 |
| B20 | all of the card payment was lost to a dispute, not judged yet, or the customer had kept the goods | not offered, and nothing is too much: the sale was not undone, and the cash took the payment's place |
| B12 | R2, R3, R4, R7, R8, R9 | refused, as an order that closed unpaid |
| B13 | a refund after the step | credited on the receipt in force, in its own month |
| B14 | the first refund is reported failed after the step | its 124 are held again, and too much; the turnover stays, and no receipt is short |
| B15 | canceled and refunded before it left | it counts as shipped now: the sale comes in once, and neither the refund nor its way back counts (T3) |
| B16 | the step pressed again, or cash collected once more | refused, R5; the further cash is a duplicate payment |
| B17 | only a payment of another amount had come, and gone back | not offered: nobody had paid it, so the cash did ([§7.3](payment-ledger.md)) |
| B18 | a duplicate payment that is still held beside the cash | the sale is put back, and the duplicate stays too much |
| B19 | units that staff put back into stock | asked of every line (U3): a refund by lines was of the sale before, and says nothing of this one |

- **Status.** One that was COMPLETED or DELIVERED keeps its status and its day. Points
  that the refund took back are not given again; an order that had earned none because
  of it earns them now.
- **VAT. Our reading:** each document is of something that happened: the sale, the
  refund, and the cash. So no return is amended for them, unlike the credit of a close,
  which described a return that never was. The one thing the order's note adds is of B1
  when the parcel left in an earlier month than the new receipt: the VAT belongs to the
  period the parcel left (ν.5144/2024 art. 21 par. 1, below).
- **Another courier company's cash. Known limit:** staff cannot record it for an order
  whose payment went back ([row 9a](other-couriers-cash.md)), so the step is not
  reached. They issue the receipt themselves, and the sale stays out of the turnover.
- **The months.** Out when it went back, in again with the step, less what was given back
  of the cash until then, in whatever month that was. Of an order that had not left
  before the step, a gift card given back earlier counts with the step too. So a past
  month never moves ([turnover-report.md](../turnover-report.md)).

Every row is a test in `tests/integration/order/test_kept_goods_after_a_refund.py`,
B17 and V7 in `test_money_that_never_paid.py`. What each month says before the step
and after it is `test_kept_goods_past_months.py`.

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
  questions and answers 2025, printed p. 178, question 24, on the canceling document:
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
  In two, the tax is still due once, in the period the parcel left. **Our reading** is
  that the store does two things, which the order's note says with the number and the
  day of the credit:
  1. it amends the VAT return of the credit's period, so that it does not take the
     credit off;
  2. it leaves the VAT of the new receipt out of the return of that receipt's own
     period.

  For a sale of 124 whose parcel left in January, credited in February and with its new
  receipt in March, the documents say 24, -24 and 24. The returns say 24 in January and
  nothing of this sale in February or March. The first step alone would declare 48.
