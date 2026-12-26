"""What each store setting is called, what it does and what its value says.

The texts are declared with the setting (``settings.store_settings``) and are
never stored in a store's rows, so a release changes them for every store.
This module reads them, puts a value in words ("24 hours", "Off") and finds
the settings a term means: the settings page and the ⌘K palette both search
through :func:`matching_names`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.utils import formats, translation
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext_lazy
from django_stubs_ext import StrOrPromise

from admin.displays import money
from admin.search import ANYWHERE, fold, rank
from search.transliteration import (
    greeklish_shadow,
    greeklish_shadow_alt,
    greeklish_variants,
)

#: The subject of the settings only the platform changes.
PLATFORM = "platform"

#: The groups of the settings page, in its order.
SUBJECTS: Mapping[str, StrOrPromise] = {
    "store": gettext_lazy("Store and contact"),
    "appearance": gettext_lazy("How the store looks"),
    "products": gettext_lazy("Products and reviews"),
    "orders": gettext_lazy("Orders and checkout"),
    "shipping": gettext_lazy("Shipping and returns"),
    "business": gettext_lazy("Business details"),
    "receipts": gettext_lazy("Receipts and myDATA"),
    "promotions": gettext_lazy("Promotions and gift cards"),
    "loyalty": gettext_lazy("Loyalty"),
    "wholesale": gettext_lazy("Wholesale"),
    "emails": gettext_lazy("Emails to customers"),
    "blog": gettext_lazy("Blog"),
    "ai": gettext_lazy("AI assistants"),
    "marketing": gettext_lazy("Ads, statistics and search engines"),
    "data": gettext_lazy("How long data is kept"),
    PLATFORM: gettext_lazy("Platform only"),
}

#: Money is written by ``admin.displays.money``.
MONEY = "money"

#: What a number counts, as it reads beside the number.
UNITS: Mapping[str, Any] = {
    "seconds": ngettext_lazy("%(count)s second", "%(count)s seconds", "n"),
    "minutes": ngettext_lazy("%(count)s minute", "%(count)s minutes", "n"),
    "hours": ngettext_lazy("%(count)s hour", "%(count)s hours", "n"),
    "days": ngettext_lazy("%(count)s day", "%(count)s days", "n"),
    "megabytes": ngettext_lazy("%(count)s MB", "%(count)s MB", "n"),
    "points": ngettext_lazy("%(count)s point", "%(count)s points", "n"),
    "orders": ngettext_lazy("%(count)s order", "%(count)s orders", "n"),
    "emails": ngettext_lazy("%(count)s email", "%(count)s emails", "n"),
    "files": ngettext_lazy("%(count)s file", "%(count)s files", "n"),
    "friends": ngettext_lazy("%(count)s friend", "%(count)s friends", "n"),
    "quizzes": ngettext_lazy("%(count)s quiz", "%(count)s quizzes", "n"),
}

#: The label of the box a value is typed in, where the unit is not already in
#: the setting's name.
BOX_LABELS: Mapping[str | None, StrOrPromise] = {
    "seconds": gettext_lazy("Value, in seconds"),
    "minutes": gettext_lazy("Value, in minutes"),
    "hours": gettext_lazy("Value, in hours"),
    "days": gettext_lazy("Value, in days"),
    "megabytes": gettext_lazy("Value, in MB"),
    MONEY: gettext_lazy("Amount, in the store's currency"),
}


@dataclass(frozen=True, slots=True, kw_only=True)
class SettingText:
    """One declared setting, as a shop owner reads it."""

    name: str
    type: str
    default: Any
    subject: str
    label: StrOrPromise
    help: StrOrPromise
    unit: str | None = None
    none: StrOrPromise | None = None
    choices: Mapping[Any, StrOrPromise] | None = None
    example: str = ""

    @property
    def box_label(self) -> StrOrPromise:
        return BOX_LABELS.get(self.unit) or gettext_lazy("Value")

    @property
    def is_choice(self) -> bool:
        """Whether the value is one of ``choices`` (a JSON list's are what
        its items can be)."""
        return self.choices is not None and self.type != "json"

    def in_words(self, value: Any) -> str:
        """What *value* means: "On", "24 hours", "The store"."""
        if isinstance(value, bool):
            return _("On") if value else _("Off")
        if self.is_choice:
            return self._item(value)
        if value in (None, "", 0) or value == [] or value == {}:
            if self.none is not None:
                return str(self.none)
            if value != 0:
                return _("Not set")
        if isinstance(value, Mapping):
            if "enabled" in value:
                return self.in_words(bool(value["enabled"]))
            return _("Filled in")
        if isinstance(value, list):
            if any(isinstance(item, Mapping) for item in value):
                return _("Filled in")
            return ", ".join(self._item(item) for item in value)
        return self._item(value)

    def _item(self, value: Any) -> str:
        if self.choices is not None and value in self.choices:
            return str(self.choices[value])
        if isinstance(value, int | float | Decimal):
            return self._number(Decimal(str(value)))
        return str(value)

    def _number(self, number: Decimal) -> str:
        if self.unit == MONEY:
            return money(number)
        whole = number == number.to_integral_value()
        count = formats.number_format(
            int(number) if whole else number.normalize()
        )
        if self.unit is None:
            return count
        # A fraction is never one of anything.
        return UNITS[self.unit] % {
            "n": int(number) if whole else 2,
            "count": count,
        }


def _read(entry: Mapping[str, Any]) -> SettingText:
    text = SettingText(
        name=entry["name"],
        type=entry["type"],
        default=entry["value"],
        **{
            key: entry[key]
            for key in (
                "subject",
                "label",
                "help",
                "unit",
                "none",
                "choices",
                "example",
            )
            if key in entry
        },
    )
    if text.subject not in SUBJECTS:
        raise ValueError(f"{text.name}: {text.subject} is not a subject")
    if text.unit not in {None, MONEY, *UNITS}:
        raise ValueError(f"{text.name}: {text.unit} is not a unit")
    return text


#: Every declared setting, by subject and then as declared.
SETTING_TEXTS: Mapping[str, SettingText] = {
    text.name: text
    for text in sorted(
        map(_read, settings.EXTRA_SETTINGS_DEFAULTS),
        key=lambda text: list(SUBJECTS).index(text.subject),
    )
}


def names_for(*, platform: bool) -> frozenset[str]:
    """The settings a viewer has: all of them for the platform's team, else
    those a store decides itself."""
    return frozenset(
        name
        for name, text in SETTING_TEXTS.items()
        if platform or text.subject != PLATFORM
    )


def _spellings(text: str) -> tuple[str, ...]:
    """*text* as it is searched: folded, and its Greek words in the Latin
    letters people type them in, as the store's own search indexes them
    (``search.transliteration``)."""
    greeklish = (
        greeklish_shadow(text),
        greeklish_shadow_alt(text),
        greeklish_variants(text),
    )
    return (fold(text), *(fold(each) for each in greeklish if each))


def matching_names(term: str) -> list[str]:
    """The settings *term* means, best first.

    Every word of it is found in the setting's name, text, subject or code
    name, in any of the admin's languages, whatever the page's own, without
    case or accents, and Greek typed in Latin letters: «μεταφορικα»,
    "metaforika", "shipping" and "ACS_" all find ACS. A name
    that says the term comes first, then the settings of a subject that says
    it, then a text that mentions it.
    """
    folded = fold(term.strip())
    words = folded.split()
    in_subject, in_text = ANYWHERE + 1, ANYWHERE + 2
    found: dict[str, int] = {}
    for language, _name in settings.LANGUAGES:
        with translation.override(language):
            for text in SETTING_TEXTS.values():
                labels = _spellings(str(text.label))
                subject = " ".join(_spellings(str(SUBJECTS[text.subject])))
                haystack = " ".join(
                    (
                        fold(text.name),
                        *labels,
                        subject,
                        *_spellings(str(text.help)),
                    )
                )
                if not all(word in haystack for word in words):
                    continue
                place = min(
                    (
                        found_at
                        for label in labels
                        if (found_at := rank(label, folded)) is not None
                    ),
                    default=in_subject if folded in subject else in_text,
                )
                found[text.name] = min(found.get(text.name, in_text), place)
    order = list(SETTING_TEXTS)
    return sorted(found, key=lambda name: (found[name], order.index(name)))


def by_subject(rows: Iterable[Any]) -> list[dict[str, Any]]:
    """The settings page: *rows* (``Setting``) under their subjects, each
    with its text and its value in words."""
    settings_by_name = {row.name: row for row in rows}
    groups: dict[str, dict[str, Any]] = {}
    for name, text in SETTING_TEXTS.items():
        row = settings_by_name.get(name)
        if row is None:
            continue
        group = groups.setdefault(
            text.subject, {"title": SUBJECTS[text.subject], "settings": []}
        )
        group["settings"].append(
            {
                "pk": row.pk,
                "text": text,
                "value": text.in_words(row.value),
                "is_off": row.value is False,
            }
        )
    return list(groups.values())
