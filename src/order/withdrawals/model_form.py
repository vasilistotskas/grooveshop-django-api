"""The model withdrawal form of Directive 2011/83/EU, Annex I(B).

The wording is the Directive's own, in each language the platform writes,
copied from the Official Journal (32011L0083) with the first indent as
Directive (EU) 2019/2161 art. 4(15)(b) replaced it (the trader's name,
geographical address and email address; the fax number is gone). Directive
(EU) 2023/2673 changed Annex I(A) only. It is data, not a message for the
translation catalogue: a translator's rewording would no longer be the
model form the law sets out, so a change here is a change of the law.

The form leaves the trader's details for the trader to fill in; the order
confirmation's PDF (``order.confirmation_documents``) prints the store's
legal identity there and leaves every other line for the consumer.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ModelWithdrawalForm:
    """One language's text of the form, line by line."""

    title: str
    #: The bracketed instruction under the title.
    instruction: str
    #: The first indent, up to where the trader's details go.
    addressee: str
    #: The indents the consumer completes, in the Directive's order.
    lines: tuple[str, ...]
    #: The footnote the ``(*)`` marks point to.
    footnote: str


MODEL_WITHDRAWAL_FORMS: dict[str, ModelWithdrawalForm] = {
    "el": ModelWithdrawalForm(
        title="Υπόδειγμα εντύπου υπαναχώρησης",
        instruction=(
            "(συμπληρώστε και επιστρέψτε το παρόν έντυπο μόνο εάν "
            "επιθυμείτε να υπαναχωρήσετε από τη σύμβαση)"
        ),
        addressee="Προς",
        lines=(
            (
                "Γνωστοποιώ/Γνωστοποιούμε (*) με την παρούσα ότι "
                "υπαναχωρώ/υπαναχωρούμε (*) από τη σύμβασή μου/μας (*) πώλησης "
                "των ακόλουθων αγαθών (*)/παροχής της ακόλουθης υπηρεσίας (*)"
            ),
            "Που παραγγέλθηκε(-αν) στις (*)/που παρελήφθη(-σαν) στις (*)",
            "Όνομα καταναλωτή(-ών)",
            "Διεύθυνση καταναλωτή(-ών)",
            (
                "Υπογραφή καταναλωτή(-ών) (μόνο εάν το παρόν έντυπο "
                "κοινοποιηθεί σε χαρτί)"
            ),
            "Ημερομηνία",
        ),
        footnote="(*) Διαγράφεται η περιττή ένδειξη.",
    ),
    "en": ModelWithdrawalForm(
        title="Model withdrawal form",
        instruction=(
            "(complete and return this form only if you wish to withdraw "
            "from the contract)"
        ),
        addressee="To",
        lines=(
            (
                "I/We (*) hereby give notice that I/We (*) withdraw from my/our "
                "(*) contract of sale of the following goods (*)/for the "
                "provision of the following service (*),"
            ),
            "Ordered on (*)/received on (*),",
            "Name of consumer(s),",
            "Address of consumer(s),",
            (
                "Signature of consumer(s) (only if this form is notified on "
                "paper),"
            ),
            "Date",
        ),
        footnote="(*) Delete as appropriate.",
    ),
}
"""The form in each language of ``settings.LANGUAGES``; a test holds the
two in step."""
