"""The model withdrawal form exists in every language the platform writes,
with the Directive's six indents after the addressee (Annex I(B) of
Directive 2011/83/EU)."""

from django.conf import settings

from order.withdrawals.model_form import MODEL_WITHDRAWAL_FORMS


def test_every_platform_language_has_the_form():
    assert sorted(MODEL_WITHDRAWAL_FORMS) == sorted(
        code for code, _name in settings.LANGUAGES
    )


def test_each_language_has_the_annex_indents():
    assert {
        code: len(form.lines) for code, form in MODEL_WITHDRAWAL_FORMS.items()
    } == {
        "el": 6,
        "en": 6,
    }


def test_the_addressee_is_the_amended_first_indent():
    """Directive (EU) 2019/2161 art. 4(15)(b) took the fax number out of
    the first indent: the trader inserts name, address and email."""
    assert MODEL_WITHDRAWAL_FORMS["el"].addressee == "Προς"
    assert MODEL_WITHDRAWAL_FORMS["en"].addressee == "To"
