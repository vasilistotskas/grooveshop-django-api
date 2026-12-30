"""The names and texts of the store settings (``admin.setting_texts``).

Each is written from the code that reads the setting, so what a text says of
the accepted values is held here against the setting's own validator.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path

import polib
import pytest
from django.conf import settings
from django.utils import translation
from extra_settings.utils import import_function

from admin.features import FEATURES
from admin.setting_texts import (
    PLATFORM,
    SETTING_TEXTS,
    SUBJECTS,
    matching_names,
    names_for,
)
from core.store_setting_shapes import RETURN_FEES_CHOICES
from loyalty.enum import PriceBasis
from shipping_boxnow.enum import BoxNowCompartmentSize
from tenant.features import STORE_PREFERENCES
from tenant.validators import BLOG_COVER_CROP_POSITIONS

DECLARED = {entry["name"]: entry for entry in settings.EXTRA_SETTINGS_DEFAULTS}

#: Names the glossary keeps in English in the Greek admin.
ENGLISH_IN_GREEK = {"Newsletter"}

GREEK = re.compile(r"[ά-ώ]", re.IGNORECASE)


@pytest.fixture(scope="module")
def greek() -> dict[str, str]:
    """The Greek catalogue as committed, whatever is compiled here."""
    catalogue = polib.pofile(
        str(
            Path(settings.SRC_DIR)
            / "locale"
            / "el"
            / "LC_MESSAGES"
            / "django.po"
        )
    )
    return {
        entry.msgid: entry.msgstr
        for entry in catalogue
        if not entry.obsolete and not entry.fuzzy and not entry.msgctxt
    }


def english(text) -> str:
    """A lazy text's own message, untranslated."""
    with translation.override(None):
        return str(text)


def _msgid(text) -> str:
    """The catalogue's own msgid for a lazy or ``format_lazy`` text."""
    args = getattr(text, "_args", ())
    if args and not isinstance(args[0], str):
        return english(args[0])
    return english(text)


@pytest.mark.parametrize("name", DECLARED)
def test_every_declared_setting_has_its_texts_in_both_languages(name, greek):
    entry = DECLARED[name]

    assert entry["subject"] in SUBJECTS
    for key in ("label", "help"):
        text = english(entry[key])
        assert text, f"{name} has no {key}"
        assert text != name
        translated = greek[_msgid(entry[key])]
        if kw := getattr(entry[key], "_kw", None):
            translated = translated.format(
                **{k: english(v) for k, v in kw.items()}
            )
        assert GREEK.search(translated) or text in ENGLISH_IN_GREEK, (
            f"{name}: {key} is not in Greek"
        )


def test_every_subject_has_settings_and_a_name_in_both_languages(greek):
    assert {entry["subject"] for entry in DECLARED.values()} == set(SUBJECTS)
    for title in map(english, SUBJECTS.values()):
        assert GREEK.search(greek[title]) or title in {"Loyalty", "Blog"}


def test_no_two_settings_share_a_name(greek):
    labels = [english(entry["label"]) for entry in DECLARED.values()]

    assert len(set(labels)) == len(labels)
    assert len({greek[label] for label in labels}) == len(labels)


def test_a_declaration_has_no_key_nobody_reads():
    known = {
        "name",
        "type",
        "value",
        "validator",
        "subject",
        "label",
        "help",
        "unit",
        "none",
        "choices",
        "example",
    }

    assert {
        name: sorted(set(entry) - known)
        for name, entry in DECLARED.items()
        if set(entry) - known
    } == {}


@pytest.mark.parametrize(
    "name", [name for name, entry in DECLARED.items() if "example" in entry]
)
def test_an_example_is_a_value_the_setting_takes(name):
    value = json.loads(DECLARED[name]["example"])

    assert import_function(DECLARED[name]["validator"])(value) is True


def test_every_json_setting_shows_what_to_type():
    assert [
        name
        for name, entry in DECLARED.items()
        if entry["type"] == "json" and "example" not in entry
    ] == []


@pytest.mark.parametrize(
    ("name", "values"),
    [
        ("LOYALTY_PRICE_BASIS", set(PriceBasis.values)),
        ("RETURN_FEES", set(RETURN_FEES_CHOICES)),
        ("BLOG_COVER_CROP_POSITION", set(BLOG_COVER_CROP_POSITIONS)),
        ("BOXNOW_DEFAULT_COMPARTMENT_SIZE", {*BoxNowCompartmentSize}),
        ("MYDATA_ENVIRONMENT", {"dev", "prod"}),
        ("MYDATA_GIFT_CARD_PAYMENT_TYPE", {1, 2, 3, 4, 5, 6, 7}),
    ],
)
def test_the_choices_are_the_values_the_code_knows(name, values):
    assert set(DECLARED[name]["choices"]) == values


def test_a_setting_with_a_fixed_set_of_values_is_a_choice():
    assert [name for name, text in SETTING_TEXTS.items() if text.is_choice] == [
        "BOXNOW_DEFAULT_COMPARTMENT_SIZE",
        "RETURN_FEES",
        "MYDATA_ENVIRONMENT",
        "MYDATA_GIFT_CARD_PAYMENT_TYPE",
        "LOYALTY_PRICE_BASIS",
        "BLOG_COVER_CROP_POSITION",
    ]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("name", "lowest", "highest"),
    [
        ("ORDER_ONLINE_PAYMENT_HOLD_MINUTES", 30, 1092),
        ("ORDER_ONLINE_PAYMENT_GRACE_MINUTES", 0, 60),
        ("RETURN_WINDOW_DAYS", 0, 365),
        ("REVIEW_REQUEST_DELAY_DAYS", 0, 365),
        ("AGENT_PROPOSAL_TTL_MINUTES", 10, 10080),
        ("LOYALTY_STREAK_DAYS", 1, settings.LOYALTY_STREAK_MAX_DAYS),
        (
            "LOYALTY_STREAK_GRACE_DAYS",
            0,
            settings.LOYALTY_STREAK_MAX_GRACE_DAYS,
        ),
    ],
)
def test_the_range_a_text_states_is_the_one_accepted(name, lowest, highest):
    accepts = import_function(DECLARED[name]["validator"])

    assert [accepts(lowest), accepts(highest)] == [True, True]
    assert [accepts(lowest - 1), accepts(highest + 1)] == [False, False]
    text = english(DECLARED[name]["help"])
    assert {str(lowest), str(highest)} <= set(re.findall(r"\d+", text))


@pytest.mark.django_db
def test_the_longest_time_to_pay_states_its_own_limit():
    entry = DECLARED["ORDER_ONLINE_PAYMENT_MAX_HOLD_MINUTES"]
    accepts = import_function(entry["validator"])

    assert [accepts(1092), accepts(1093)] == [True, False]
    assert "to 1092" in english(entry["help"])


@pytest.mark.parametrize(
    ("name", "value", "greek", "english"),
    [
        ("CART_ENABLED", True, "Ενεργό", "On"),
        ("CART_ENABLED", False, "Ανενεργό", "Off"),
        ("CART_ABANDONED_HOURS", 24, "24 ώρες", "24 hours"),
        ("CART_ABANDONED_HOURS", 1, "1 ώρα", "1 hour"),
        ("CART_ABANDONED_HOURS", 0, "0 ώρες", "0 hours"),
        ("CONTACT_RETENTION_DAYS", 0, "Για πάντα", "For ever"),
        (
            "GIFT_CARD_MAX_AMOUNT",
            Decimal("500.0000000000"),
            "€500,00",
            "€500.00",
        ),
        (
            "LOYALTY_POINTS_FACTOR",
            Decimal("1.5000000000"),
            "1,5 πόντοι",
            "1.5 points",
        ),
        (
            "LOYALTY_REDEMPTION_RATIO_EUR",
            Decimal("100.0000000000"),
            "100 πόντοι",
            "100 points",
        ),
        ("RETURN_FEES", "", "Δεν δηλώνεται", "Not stated"),
        ("RETURN_FEES", "free", "Το κατάστημα", "The store"),
        (
            "BOXNOW_DEFAULT_COMPARTMENT_SIZE",
            2,
            "Μεσαία θυρίδα",
            "Medium locker",
        ),
        ("INVOICE_SELLER_CITY", "", "Δεν έχει οριστεί", "Not set"),
        ("INVOICE_SELLER_CITY", "Βόλος", "Βόλος", "Βόλος"),
        ("MYDATA_ISSUER_BRANCH", 0, "Έδρα", "Head office"),
        ("MYDATA_ISSUER_BRANCH", 3, "3", "3"),
        ("CHECKOUT_ABANDONMENT_REMINDER_HOURS", [], "Ανενεργό", "Off"),
        (
            "CHECKOUT_ABANDONMENT_REMINDER_HOURS",
            [1, 24],
            "1 ώρα, 24 ώρες",
            "1 hour, 24 hours",
        ),
        (
            "SOCIAL_LOGIN_PROVIDERS",
            ["*"],
            "Όλοι οι διαθέσιμοι",
            "All available",
        ),
        (
            "SOCIAL_LOGIN_PROVIDERS",
            ["google", "apple"],
            "Google, apple",
            "Google, apple",
        ),
        ("ANNOUNCEMENT_BAR", {}, "Δεν έχει οριστεί", "Not set"),
        ("ANNOUNCEMENT_BAR", {"enabled": True, "text": "x"}, "Ενεργό", "On"),
        ("FUNDING_BANNER", {"enabled": False}, "Ανενεργό", "Off"),
        ("STORE_OFFICES", [{"label": "x"}], "Συμπληρωμένο", "Filled in"),
        ("BUSINESS_HOURS", {"schedule": {}}, "Συμπληρωμένο", "Filled in"),
    ],
)
def test_a_value_reads_in_words(name, value, greek, english):
    said = {}
    for language in ("el", "en"):
        with translation.override(language):
            said[language] = SETTING_TEXTS[name].in_words(value)

    assert said == {"el": greek, "en": english}


def test_every_declared_default_reads_in_words():
    with translation.override("en"):
        said = {
            name: text.in_words(text.default)
            for name, text in SETTING_TEXTS.items()
        }

    assert [name for name, words in said.items() if not words] == []


SHIPPING = {
    name for name, entry in DECLARED.items() if entry["subject"] == "shipping"
}


@pytest.mark.parametrize("page_language", ["el", "en"])
@pytest.mark.parametrize(
    "term",
    ["μεταφορικά", "μεταφορικα", "ΜΕΤΑΦΟΡΙΚΑ", "metaforika", "shipping"],
)
def test_shipping_is_found_in_either_language_with_or_without_accents(
    term, page_language
):
    with translation.override(page_language):
        found = matching_names(term)

    assert set(found) >= SHIPPING
    assert len(SHIPPING) == 6
    assert "LOYALTY_ENABLED" not in found


@pytest.mark.parametrize(
    ("term", "first"),
    [
        ("δωροκαρτες", "GIFT_CARDS_ENABLED"),
        ("gift cards", "GIFT_CARDS_ENABLED"),
        ("wholesale prices", "B2B_WHOLESALE_ENABLED"),
        ("DISPATCH_CUTOFF", "DISPATCH_CUTOFF"),
        ("αφμ", "INVOICE_SELLER_VAT_ID"),
        # Greek in Latin letters, in more than one way of typing it.
        ("dorokartes", "GIFT_CARDS_ENABLED"),
        ("dwrokartes", "GIFT_CARDS_ENABLED"),
        ("kritikes proionton", "PRODUCT_REVIEWS_ENABLED"),
    ],
)
def test_a_name_that_says_the_term_comes_before_a_text(term, first):
    assert matching_names(term)[0] == first


def test_the_settings_of_a_subject_come_before_a_text_that_mentions_it():
    found = matching_names("μεταφορικά")

    # The one name that says it, the rest of the subject, then two texts.
    assert found[0] == "ACS_DYNAMIC_PRICING_ENABLED"
    assert set(found[:6]) == SHIPPING
    assert found[6:] == ["ANNOUNCEMENT_BAR", "PRODUCT_ASSURANCES_ENABLED"]


@pytest.mark.parametrize(
    ("term", "also"),
    [
        ("εγκαταλελειμμένα καλάθια", set()),
        ("egkataleleimmena kalathia", set()),
        # Its code name says it.
        ("abandoned carts", {"ABANDONED_CART_CLEANUP_DAYS"}),
    ],
)
def test_abandoned_carts_are_found_as_people_say_them(term, also):
    assert set(matching_names(term)) == {
        "CART_ABANDONED_HOURS",
        "CHECKOUT_ABANDONMENT_REMINDER_HOURS",
        *also,
    }


def test_a_code_name_finds_its_settings():
    assert set(matching_names("invoice_seller_")) == {
        name for name in DECLARED if name.startswith("INVOICE_SELLER_")
    }


def test_nothing_is_found_for_a_word_no_text_has():
    assert matching_names("ελικόπτερο") == []


def test_what_only_the_platform_changes():
    assert names_for(platform=True) - names_for(platform=False) == {
        "ABANDONED_CART_CLEANUP_DAYS",
        "DEMO_ACCOUNT_B2B_EMAIL",
        "DEMO_ACCOUNT_B2B_PASSWORD",
        "DEMO_ACCOUNT_EMAIL",
        "DEMO_ACCOUNT_ENABLED",
        "DEMO_ACCOUNT_PASSWORD",
        "LOYALTY_REDEMPTION_RATIO_USD",
        "MYDATA_REQUEST_TIMEOUT_SECONDS",
        "ORDER_UNPAID_ONLINE_ALERT_THRESHOLD",
        "SEARCH_MAX_LIMIT",
    }
    assert names_for(platform=True) == set(DECLARED)


def test_a_store_finds_the_switch_of_every_feature():
    """The menu and the builder send its team to these."""
    switches = {
        gate.setting_key
        for feature in FEATURES.values()
        for gate in feature.settings
    }

    assert switches <= names_for(platform=False)
    assert set(STORE_PREFERENCES.values()) - names_for(platform=False) == {
        "DEMO_ACCOUNT_ENABLED"
    }
    assert PLATFORM == list(SUBJECTS)[-1]
