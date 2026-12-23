"""The privacy policy describes the checkout reminders a store sends.

The section is a generated block (``page_config.legal_disclosures``): it
is there only while ``cart.checkout_reminder`` really sends reminders, and
every duration in it is the one the code deletes by.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from cart.checkout_reminder import ended_visits
from cart.models import Cart, CheckoutVisit
from cart.reminder_switch import REMINDER_EMAIL
from emails.models import EmailSwitch
from page_config.legal_disclosures import expand_generated_blocks
from tests.utils.checkout_reminders import set_reminder_hours
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.store_settings import (
    set_store_setting_int,
    switch_store_settings,
)

pytestmark = pytest.mark.django_db

MARKER = '<div id="checkout-reminders"><p>note</p></div>'

ACCOUNTS = {
    "en": (
        (
            "\n<li>If you have an account and have already bought from the store: "
            "without your prior consent, as Article 11(3) of Greek Law 3471/2006 "
            "allows for similar products of the store, on the condition that you "
            "can object, easily and free of charge, both when your address is "
            "collected and in every message.</li>"
        ),
        (
            " If you have an account, you can also switch them off in its email "
            "preferences at any time."
        ),
        (
            " An account's cart is kept until you place your order, empty it or "
            "delete the account."
        ),
    ),
    "el": (
        (
            "\n<li>Αν έχετε λογαριασμό και έχετε ήδη αγοράσει από το κατάστημα: "
            "χωρίς προηγούμενη συγκατάθεσή σας, όπως επιτρέπει το άρθρο 11 παρ. 3 "
            "του ν. 3471/2006 για παρόμοια προϊόντα του καταστήματος, υπό την "
            "προϋπόθεση ότι μπορείτε να αντιταχθείτε, με εύκολο τρόπο και δωρεάν, "
            "τόσο κατά τη συλλογή της διεύθυνσής σας όσο και σε κάθε μήνυμα.</li>"
        ),
        (
            " Αν έχετε λογαριασμό, μπορείτε επίσης να τις απενεργοποιήσετε "
            "οποτεδήποτε από τις προτιμήσεις email του λογαριασμού."
        ),
        (
            " Το καλάθι ενός λογαριασμού τηρείται μέχρι να παραγγείλετε, να το "
            "αδειάσετε ή να διαγράψετε τον λογαριασμό."
        ),
    ),
}


def _section(language: str, *, accounts: bool) -> str:
    """The whole section of a store that reminds after 1 and 24 hours."""
    basis, preferences, cart = ACCOUNTS[language] if accounts else ("", "", "")
    return {
        "en": (
            '<section id="checkout-reminders"><h2>Reminders about your cart'
            "</h2><p>If you leave the checkout without completing your order, "
            "the store can remind you by email of the products in your cart. "
            "The reminder is a promotional message.</p>\n"
            "<p><strong>Who receives it and on which legal basis.</strong>"
            "</p>\n"
            "<ul><li>If you shop without an account: only if you tick the box "
            "for these reminders at the checkout, that is only with your "
            "consent (Article 6(1)(a) GDPR and Article 11(1) of Greek Law "
            "3471/2006). The box is optional, you find it unticked, and your "
            "order does not depend on it. Before the first reminder, the store "
            "sends you an email that tells you of this consent and has a link "
            "for withdrawing it at once. It is not sent if you have already "
            "confirmed a newsletter subscription with the same address."
            f"</li>{basis}</ul>\n"
            "<p><strong>What is kept.</strong> The products and quantities in "
            "your cart, when you were last at the checkout and which reminder "
            "was last sent to you. If you shop without an account, also your "
            "email address, the language of the page and the proof of your "
            "consent: the sentence you agreed to, the date and time, your IP "
            "address and the identification of your browser (user agent). The "
            "store also keeps when it sent you the email about your consent "
            "and which reminders that email allowed for. From the log of its "
            "emails, the store sees whether it sent that email to your address "
            "in the last 7 days, so that it does not repeat it, and limits how "
            "many it sends."
            "</p>\n"
            "<p><strong>How to stop the reminders.</strong> Every reminder has "
            "a link for stopping them. If you shop without an account, you can "
            f"also untick the box at the checkout.{preferences} Withdrawing "
            "your consent does not affect the lawfulness of what was sent "
            "before it. When you unsubscribe, the store keeps your choice, "
            "with your address in a hashed form, so that it does not send you "
            "another.</p>\n"
            "<p><strong>How long it is kept.</strong></p>\n"
            "<ul><li>What is kept for the reminders is deleted when you place "
            "your order and, in any case, about 2 days after you were last at "
            "the checkout. If you shop without an account, your email address "
            "is deleted sooner, once the last reminder has been sent or you "
            "stop them.</li>\n"
            "<li>If you shop without an account and a reminder was sent to "
            "you, the proof of your consent is kept, with your address in a "
            "hashed form, for 30 days after the last reminder, so that the "
            "store can demonstrate your consent (Article 7(1) GDPR) and limit "
            "how often it reminds the same address.</li>\n"
            "<li>The cart itself: if you shop without an account, it is "
            "deleted once it has not been used for 30 days."
            f"{cart}</li></ul></section>\n"
        ),
        "el": (
            '<section id="checkout-reminders"><h2>Υπενθυμίσεις για το καλάθι '
            "σας</h2><p>Αν φύγετε από την ολοκλήρωση αγοράς χωρίς να "
            "ολοκληρώσετε την παραγγελία σας, το κατάστημα μπορεί να σας "
            "υπενθυμίσει με email τα προϊόντα που έχετε στο καλάθι σας. Η "
            "υπενθύμιση είναι διαφημιστικό μήνυμα.</p>\n"
            "<p><strong>Ποιοι τη λαμβάνουν και με ποια νομική βάση.</strong>"
            "</p>\n"
            "<ul><li>Αν αγοράζετε χωρίς λογαριασμό: μόνο αν επιλέξετε το "
            "πλαίσιο για τις υπενθυμίσεις αυτές στην ολοκλήρωση αγοράς, δηλαδή "
            "μόνο με τη συγκατάθεσή σας (άρθρο 6 παρ. 1 στοιχ. α΄ ΓΚΠΔ και "
            "άρθρο 11 παρ. 1 ν. 3471/2006). Το πλαίσιο είναι προαιρετικό, δεν "
            "είναι προεπιλεγμένο και η παραγγελία σας δεν εξαρτάται από αυτό. "
            "Πριν από την πρώτη υπενθύμιση, το κατάστημα σας στέλνει ένα email "
            "που σας ενημερώνει για τη συγκατάθεση αυτή και έχει σύνδεσμο για "
            "να την ανακαλέσετε αμέσως. Δεν αποστέλλεται αν έχετε ήδη "
            "επιβεβαιώσει εγγραφή στο newsletter με την ίδια διεύθυνση."
            f"</li>{basis}</ul>\n"
            "<p><strong>Ποια στοιχεία τηρούνται.</strong> Τα προϊόντα και οι "
            "ποσότητες του καλαθιού σας, πότε ήσασταν τελευταία φορά στην "
            "ολοκλήρωση αγοράς και ποια υπενθύμιση σας στάλθηκε τελευταία. Αν "
            "αγοράζετε χωρίς λογαριασμό, επίσης η διεύθυνση email σας, η "
            "γλώσσα της σελίδας και η απόδειξη της συγκατάθεσής σας: η πρόταση "
            "με την οποία συμφωνήσατε, η ημερομηνία και η ώρα, η διεύθυνση IP "
            "σας και η ταυτότητα του προγράμματος περιήγησής σας (user agent). "
            "Το κατάστημα τηρεί επίσης πότε σας έστειλε το email για τη "
            "συγκατάθεσή σας και ποιες υπενθυμίσεις προέβλεπε το email αυτό. "
            "Από το αρχείο των email του, το κατάστημα βλέπει αν έστειλε το "
            "email αυτό στη διεύθυνσή σας τις τελευταίες 7 ημέρες, ώστε να μην "
            "το επαναλάβει, και περιορίζει πόσα στέλνει."
            "</p>\n"
            "<p><strong>Πώς σταματάτε τις υπενθυμίσεις.</strong> Κάθε "
            "υπενθύμιση έχει σύνδεσμο για να τις σταματήσετε. Αν αγοράζετε "
            "χωρίς λογαριασμό, μπορείτε επίσης να αποεπιλέξετε το πλαίσιο στην "
            f"ολοκλήρωση αγοράς.{preferences} Η ανάκληση της συγκατάθεσής σας "
            "δεν θίγει τη νομιμότητα όσων στάλθηκαν πριν από αυτήν. Όταν "
            "διαγραφείτε από τις υπενθυμίσεις, το κατάστημα τηρεί την επιλογή "
            "σας, με τη διεύθυνσή σας σε κατακερματισμένη (hashed) μορφή, ώστε "
            "να μη σας στείλει άλλη.</p>\n"
            "<p><strong>Για πόσο τηρούνται.</strong></p>\n"
            "<ul><li>Όσα τηρούνται για τις υπενθυμίσεις διαγράφονται μόλις "
            "παραγγείλετε και, σε κάθε περίπτωση, περίπου 2 ημέρες αφότου "
            "ήσασταν τελευταία φορά στην ολοκλήρωση αγοράς. Αν αγοράζετε χωρίς "
            "λογαριασμό, η διεύθυνση email σας διαγράφεται νωρίτερα, μόλις "
            "σταλεί η τελευταία υπενθύμιση ή μόλις τις σταματήσετε.</li>\n"
            "<li>Αν αγοράζετε χωρίς λογαριασμό και σας στάλθηκε υπενθύμιση, η "
            "απόδειξη της συγκατάθεσής σας τηρείται, με τη διεύθυνσή σας σε "
            "κατακερματισμένη (hashed) μορφή, για 30 ημέρες μετά την τελευταία "
            "υπενθύμιση, ώστε το κατάστημα να μπορεί να αποδείξει τη "
            "συγκατάθεσή σας (άρθρο 7 παρ. 1 ΓΚΠΔ) και να περιορίζει το πόσο "
            "συχνά στέλνει υπενθυμίσεις στην ίδια διεύθυνση.</li>\n"
            "<li>Το ίδιο το καλάθι: αν αγοράζετε χωρίς λογαριασμό, διαγράφεται "
            "όταν μείνει αχρησιμοποίητο για 30 ημέρες."
            f"{cart}</li></ul></section>\n"
        ),
    }[language]


@pytest.fixture(autouse=True)
def store():
    previous = bind_store_tenant(store_tenant("reminds"))
    yield
    unbind_store_tenant(previous)


@pytest.mark.parametrize("language", ["el", "en"])
@pytest.mark.parametrize("accounts", [True, False], ids=["accounts", "guests"])
def test_a_store_that_reminds_says_so_in_full(language, accounts):
    """A store without customer accounts reminds its guests alone, so its
    policy says nothing of accounts."""
    set_reminder_hours(1, 24)
    switch_store_settings(CUSTOMER_ACCOUNTS_ENABLED=accounts)

    assert expand_generated_blocks(MARKER, language=language) == _section(
        language, accounts=accounts
    )


def _no_hours() -> None:
    set_reminder_hours()


def _email_off() -> None:
    EmailSwitch.objects.create(type_key=REMINDER_EMAIL)


def _cart_off() -> None:
    switch_store_settings(CART_ENABLED=False)


@pytest.mark.parametrize("switch_off", [_no_hours, _email_off, _cart_off])
def test_a_store_that_does_not_remind_says_nothing(switch_off):
    set_reminder_hours(1, 24)
    switch_off()

    assert expand_generated_blocks(MARKER, language="en") == ""


@pytest.mark.parametrize(
    ("hours", "days"),
    [((1,), 2), ((1, 24), 2), ((1, 25), 3), ((168,), 8)],
)
def test_the_days_stated_are_the_days_kept(hours, days):
    """The last step's hours and its catch-up time, in whole days: a visit
    of that age is one the hourly sweep deletes, one a day younger is not."""
    set_reminder_hours(*hours)

    def ended(age: timedelta) -> bool:
        visit = CheckoutVisit.objects.create(
            cart=Cart.objects.create(), checkout_at=timezone.now() - age
        )
        return ended_visits().filter(pk=visit.pk).exists()

    assert (
        f"about {days} days after you were last at the checkout"
        in expand_generated_blocks(MARKER, language="en")
    )
    assert (ended(timedelta(days=days)), ended(timedelta(days=days - 1))) == (
        True,
        False,
    )


@pytest.mark.parametrize(
    ("days", "stated"), [(1, "for 1 day."), (45, "for 45 days.")]
)
def test_a_guest_cart_is_kept_for_the_days_the_store_set(days, stated):
    set_reminder_hours(1, 24)
    set_store_setting_int("OLD_GUEST_CART_CLEANUP_DAYS", days)

    assert (
        f"it is deleted once it has not been used {stated}"
        in expand_generated_blocks(MARKER, language="en")
    )
