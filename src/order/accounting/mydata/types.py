"""AADE enum constants used in myDATA payloads.

Kept as module-level constants (not ``IntEnum``) because AADE ships
these as plain integer / string codes in the XSD — using Python
enums would add serialisation friction with no type-safety upside.

Source: AADE myDATA API Documentation v1.0.12.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

# ── invoiceType: the document-kind enum ──────────────────────────
#
# The platform issues retail documents only, over the ERP ``SendInvoices``
# channel: the retail receipt (11.1, ΕΛΠ art. 12(1)), the retail credit
# document (11.4, art. 12(4)), and for a parcel that comes back undelivered
# the quantity receipt of its goods (10.2, Α.1123/2024 Annex ΙΙ §1.2.4.2),
# which carries no value. Invoices (1.1) and credit invoices (5.1)
# are NOT issued here: from 2.11.2026 AADE decision Α.1128/2025 art. 1(2)
# requires them to come from a licensed provider or AADE's timologio app,
# and an ERP-issued one counts as not issued.
INVOICE_TYPE_RETAIL_RECEIPT = "11.1"  # Α.Λ.Π. — retail sales receipt
INVOICE_TYPE_RETAIL_CREDIT = "11.4"  # Πιστωτικό Στοιχείο Λιανικής
INVOICE_TYPE_RETURN_RECEIPT = "10.2"  # Δελτίο Ποσοτικής Παραλαβής

# ── paymentMethodDetails.type ────────────────────────────────────
#
# Strictly per AADE v1.0.10 annex 8.12 (PDF lines 5507–5511). Ordering
# here MUST match the spec numbering — an earlier version of this
# module had every code shifted by one, which silently sent
# "Μετρητά" (cash) for every card payment and "POS" for every COD
# order. The spec table is the only source of truth.
PAYMENT_METHOD_CASH = 3  # Μετρητά — cash / cash on delivery
PAYMENT_METHOD_WEB_BANKING = 6  # Web Banking
PAYMENT_METHOD_POS_CARD = 7  # POS / e-POS — card online & terminals

# ── vatCategory: AADE code for each rate band ────────────────────
# Standard mainland rates 1–3; island-discount rates 4–6; zero /
# exempt / reverse-charge 7–8; 2023 law 5057 additions 9–10.
VAT_CATEGORY_24 = 1  # 24 %
VAT_CATEGORY_13 = 2  # 13 %
VAT_CATEGORY_6 = 3  # 6 %
VAT_CATEGORY_17 = 4  # 17 % (island discount)
VAT_CATEGORY_9 = 5  # 9 % (island discount)
VAT_CATEGORY_4 = 6  # 4 % (island discount)
VAT_CATEGORY_0 = 7  # 0 %
VAT_CATEGORY_NONE = 8  # a document without value (Α.1123 Annex ΙΙ §11.2)
VAT_CATEGORY_3 = 9  # 3 % (law 5057/2023)


# ── vatExemptionCategory ─────────────────────────────────────────
# Required alongside ``vatCategory`` when the rate is 0 (AADE error
# 217 otherwise). We default retail 0% lines to VAT-free general
# category (no article 22-28 specifics). Extend as needed when new
# exemption paths come online.
# Code 27 is «Λοιπές Εξαιρέσεις ΦΠΑ» in the category table (myDATA REST API
# documentation v1.0.11, section 8.3); 30 is article 57, the EU OSS scheme.
VAT_EXEMPTION_NO_VAT_ARTICLES = 27


# ── Classification types for invoiceDetails + invoiceSummary ─────
# Every document MUST carry an income classification (AADE error 314
# otherwise). Goods are ``category1_1`` ("Έσοδα από Πώληση Εμπορευμάτων");
# ``category1_3`` is "Έσοδα από Παροχή Υπηρεσιών" and is wrong for a
# webshop's goods. AADE's classification combinations (v2.0.2, sheets
# 11.1 and 11.4) allow ``category1_1`` with ``E3_561_003`` ("Πωλήσεις
# Λιανικές — Ιδιωτική Πελατεία"), for the receipt and its credit alike.
CLASSIFICATION_TYPE_RETAIL_GOODS = "E3_561_003"
CLASSIFICATION_CATEGORY_GOODS_SALES = "category1_1"
# «Διακίνηση»: the one category AADE's combinations (v2.0.2, sheet 10.2)
# allow a document without value, with no E3 classification type.
CLASSIFICATION_CATEGORY_MOVEMENT = "category3"


# ── Movement indication (myDATA REST API v2.0.2) ─────────────────
# A receipt that is also the movement document (``isDeliveryNote``) states
# why the goods move (annex 8.14, ``movePurpose`` 1 = «Πώληση») and, per
# goods line, the unit its quantity counts (annex 8.13, ``measurementUnit``
# 1 = «Τεμάχια»). The address lengths AADE's ``AddressType`` allows are
# applied where the block is built (``order.accounting.movement``).
MOVE_PURPOSE_SALE = 1
# Why a 10.2 is issued (annex 8.24): «ΔΠΠ - ΜΗ/ΜΕΡΙΚΗ ΠΑΡΑΔΟΣΗ». Mandatory on
# the type (§5.3, note 20).
RECEIVING_NOTE_PURPOSE_NOT_DELIVERED = 6
MEASUREMENT_UNIT_PIECES = 1
# With ``isDeliveryNote`` AADE requires what it refuses on a Greek party's
# other documents (errors 219, 220): the issuer's name and address, a
# counterpart with its name and address, and an ``itemDescr`` (at most 300
# characters) on every line (errors 204 and 230, AADE's sandbox,
# 2026-11-20). A consumer has no VAT number: the counterpart carries the
# one AADE names for that (error 289), and ``nonObligatedRecipient`` (a
# recipient who takes no part in the digital movement process; the REST
# API documentation, §5.3, note 23). Never ``withoutDigitalTransportTracking``:
# its document is "Completed" at issue and AADE refuses to cancel it (error
# 801), and a cancel before the pickup must cancel the receipt.
COUNTERPART_WITHOUT_VAT_NUMBER = "000000000"
ITEM_DESCRIPTION_MAX_LENGTH = 300
ITEM_CODE_MAX_LENGTH = 50

# ── transmissionFailure (AadeBookInvoiceType, v2.0.2) ─────────────
# xs:byte 1-4 in the XSD. The REST API documentation (§5, the invoice
# table): 1, 2 and 4 are for documents sent by a licensed provider; 3,
# «Απώλεια διασύνδεσης», is the one value an ERP may send. Α.1233/2026 annex
# §12.1: a movement document issued during a loss of connection is issued
# «με διακριτή ένδειξη για την απώλεια διασύνδεσης» and transmitted as soon
# as the connection is back.
TRANSMISSION_FAILURE_ERP_CONNECTION_LOST = 3


# ── AADE error codes we branch on explicitly ─────────────────────
# Full catalogue lives in the AADE portal; we only name-check the
# ones with custom handling. Everything else is treated as a
# terminal ``ValidationError``.
ERROR_DUPLICATE_UID = "228"  # uid already registered under another MARK
# "Invoice with MARK ... not found": a CancelInvoice sent right after the
# registration gets it until the document is visible to the cancel (AADE's
# sandbox, 2026-11-20: within a second of the MARK; seconds later the
# cancel went through), so within MYDATA_CANCEL_NOT_FOUND_RETRY_MINUTES of
# the registration it is retried like no answer. After that AADE does not
# hold the MARK for the credentials asking (a VAT or credentials change,
# sandbox against production), and it is a refusal like any other.
ERROR_MARK_NOT_FOUND = "301"
# A second CancelInvoice of one document. A cancel is an act with a mark of its
# own (REST API v2.0.2, September 2026, §4.2.5: «Σε περίπτωση επιτυχίας η
# ακύρωση ως πράξη λαμβάνει το δικό της mark το οποίο επιστρέφεται στον χρήστη
# και το παραστατικό θεωρείται ακυρωμένο»), and it is not repeated: §7, error
# 251, «Το τιμολόγιο με MARK {mark} δεν μπορεί να ακυρωθεί επειδή έχει ήδη
# ακυρωθεί» ("cannot be cancelled because of being already cancelled"). The
# refusal does not carry the first one's mark, which
# ``RequestTransmittedDocs`` lists.
# https://www.aade.gr/sites/default/files/2026-09/myDATA%20API%20Documentation%20v2.0.2_official_erp_1.pdf
ERROR_ALREADY_CANCELED = "251"

# "IssueDate is invalid, it must be equal with current date": a return receipt
# (10.2) dated another day than the one AADE reads it on (its sandbox,
# 2026-12-23). For a uid AADE holds it answers 228 first and this one second,
# so on its own it says that nothing is registered under the uid.
ERROR_ISSUE_DATE_NOT_TODAY = "238"

# What ``ConfirmDeliveryReturn`` answers when it does not close a movement
# (DeliveryNote API v2.0.2, §6.2). 826: the movement is completed already,
# which is what was asked for. 827, 828: it is still "Registered", or in
# another status than the ones it can be closed from (§3.2.7: a rejected, a
# partial or a failed delivery), so the courier has not declared the failed
# delivery yet, and the same question can be answered later.
ERROR_MOVEMENT_COMPLETED = "826"
ERRORS_COURIER_HAS_NOT_DECLARED = frozenset({"827", "828"})

# Our own code: AADE's QR address of the receipt, the one thing
# ``ConfirmDeliveryReturn`` names a movement by, is not on its row and AADE's
# listing has none either.
ERROR_NO_QR = "NO_QR"

# Our own code: the receipt a return receipt names was canceled in myDATA, so
# there is no movement left to return.
ERROR_RECEIPT_CANCELED = "RECEIPT"

# Our own code: the customer kept the goods of a parcel that a return receipt
# was to declare back (``order.lifecycle.kept_goods``).
ERROR_GOODS_KEPT = "KEPT"

# Our own code: the receipt names a pickup point whose address the
# carrier's catalogue does not hold yet (``shipping.interfaces.
# PickupPointUnknown``), so nothing was sent. Its daily sync may add it,
# so the sweep builds it again (``order.tasks.retry_receipts_with_mydata``).
ERROR_PICKUP_POINT_UNKNOWN = "PICKUP"

# Our own code (``mydata_error_code`` is ours to fill): the last send of the
# document reached AADE without an answer (a transport error, or AADE's
# ``TechnicalError``), so it may or may not be registered. Recorded with
# the status left SUBMITTED; the next send's intent clears it.
ERROR_NO_ANSWER = "NO_ANSWER"


class MarkLookup(Enum):
    """What AADE says of a document we may have sent: it holds it under
    our uid (``FOUND``, its MARK now recorded), it lists no document under
    that uid in the document's issue window (``ABSENT``: nothing of it is
    registered), or it could not be asked or gave an answer no safe
    conclusion can be drawn from (``UNKNOWN``)."""

    FOUND = "found"
    ABSENT = "absent"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Canceled:
    """AADE holds the document canceled. *mark* is the cancellation's own, or
    ``None`` when AADE said so (error 251) and never listed it."""

    mark: int | None

    @property
    def proof(self) -> str:
        """For the order's history."""
        return (
            f"cancellation MARK={self.mark}"
            if self.mark is not None
            else "myDATA answered that it is canceled already, error "
            f"{ERROR_ALREADY_CANCELED}, and lists no MARK for it"
        )


@dataclass(frozen=True)
class NotCanceled:
    """AADE holds the document and no cancellation of it, and none it was sent
    can still land."""


@dataclass(frozen=True)
class CancelNotKnown:
    """A cancel was sent and nothing decides it yet: nobody may take the
    document for canceled, nor for standing."""


#: What became of the cancels of a document. Three types and no ``None``, so a
#: caller names the case it means (``match``, closed with ``assert_never``).
type CancelVerdict = Canceled | NotCanceled | CancelNotKnown
