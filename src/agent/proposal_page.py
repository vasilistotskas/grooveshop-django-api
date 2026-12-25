"""What the page of a waiting proposal shows: each value it would write
beside the one there now.

A person approves what they read, so the page shows exactly what changes: a
long text (an article's body) shows its changed parts only, the link and
image addresses it adds and removes are listed with their hosts in ASCII (a
look-alike letter reads as punycode), invisible and direction characters are
printed, and a cleared value says so.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal
from difflib import SequenceMatcher
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote, urlsplit

import idna
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.storage import default_storage
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, transaction
from django.db.models.fields.files import FieldFile
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from rest_framework.exceptions import APIException
from rest_framework.fields import (
    CharField,
    ChoiceField,
    DecimalField,
    ListField,
)
from rest_framework.relations import PrimaryKeyRelatedField
from rest_framework.serializers import Serializer

from agent.actions.inputs import LabelledChoiceField
from agent.actions.registry import Action
from builder.models import MediaAsset

#: A value not compared: the action reads nothing for it.
_NOT_READ = "—"

#: The "now" of a value the change publishes.
_NOT_SHOWN = _("Not shown to shoppers now")
#: A text longer than this, or holding markup, is shown by its changes.
_LONG_TEXT = 200
#: Where a long text is cut into parts to compare: after a block, a line or
#: a sentence.
_PARTS = re.compile(
    r"(?<=</p>)|(?<=</li>)|(?<=</div>)|(?<=</tr>)|(?<=</h2>)|(?<=</h3>)"
    r"|(?<=</h4>)|(?<=</blockquote>)|(?<=<br>)|(?<=<br />)|(?<=[.!;·] )"
    r"|(?<=\n)"
)
#: A browser reads any run of slashes after "http:" or "https:", or two or
#: more at the start, as the "//" before a host.
_BEFORE_HOST = re.compile(r"^(?:(https?:)/*|/{2,})", re.IGNORECASE)
#: What a browser strips from the ends of an address: controls and spaces.
_URL_ENDS = "".join(map(chr, range(33)))
#: Characters a reader cannot see that change what a text says or where it
#: leads: controls, format characters (direction marks, zero-width) and the
#: line and paragraph separators.
_HIDDEN = frozenset({"Cc", "Cf", "Zl", "Zp"})

#: What a person is told when the change broke a database constraint:
#: never the database's own text.
_CONFLICT = _(
    "It conflicts with data the store already holds. Ask for it again."
)


@dataclass(frozen=True)
class Proposal:
    """A waiting proposal as its page shows it: a row per value (label,
    proposed, now), why approving it would be refused, when it would, and
    what else follows from it or is to be read before deciding
    (``Action.effects``)."""

    rows: list[tuple[str, str, str]]
    refusal: str | None
    effects: list[str]


def visible(text: str) -> str:
    """*text* with every character a reader could not see printed."""
    return "".join(
        f"⟨U+{ord(char):04X}⟩"
        if char not in "\n\r\t" and unicodedata.category(char) in _HIDDEN
        else char
        for char in text
    )


def refusal_text(
    error: APIException | DjangoValidationError | IntegrityError,
    fields: Mapping[str, Any],
) -> str:
    """What to tell a person whose approval was refused: the error's own
    messages, each under the label of the input field it is about."""
    if isinstance(error, IntegrityError):
        return str(_CONFLICT)
    if isinstance(error, DjangoValidationError):
        return " ".join(error.messages)

    def messages(
        detail: Any, inside: Mapping[str, Any], under: list[str]
    ) -> Iterator[str]:
        if isinstance(detail, Mapping):
            for name, inner in detail.items():
                if name == "non_field_errors":
                    yield from messages(inner, inside, under)
                    continue
                field = inside.get(name)
                label = str(field.label or name) if field else str(name)
                yield from messages(
                    inner,
                    field.fields if isinstance(field, Serializer) else {},
                    [*under, label],
                )
        elif isinstance(detail, list):
            for inner in detail:
                yield from messages(inner, inside, under)
        else:
            yield f"{' / '.join(under)}: {detail}" if under else str(detail)

    return " ".join(messages(error.detail, fields, []))


class _Addresses(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: list[str] = []

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        self.found += [
            value for name, value in attrs if name in ("href", "src") and value
        ]


def _addresses(html: str) -> list[str]:
    parser = _Addresses()
    parser.feed(html)
    parser.close()
    return list(dict.fromkeys(parser.found))


def _as_a_browser_reads(url: str) -> str:
    """*url* as a browser would follow it (WHATWG URL): tabs and line breaks
    gone, a backslash a slash, and the slashes before a host made two."""
    read = url.strip(_URL_ENDS).translate({9: None, 10: None, 13: None})
    return _BEFORE_HOST.sub(
        lambda found: f"{found[1] or ''}//", read.replace("\\", "/"), count=1
    )


def _ascii_address(url: str) -> str:
    """The address a browser would open for *url*, its host in ASCII, so a
    look-alike letter shows."""
    read = _as_a_browser_reads(url)
    try:
        parts = urlsplit(read)
        host = parts.hostname
        if host is None or (host.isascii() and "%" not in host):
            return visible(read)
        # Built, not replaced: ``hostname`` keeps the case of what follows
        # a "%", so it is not found in a lowercased netloc.
        userinfo, at, _host = parts.netloc.rpartition("@")
        port = f":{parts.port}" if parts.port is not None else ""
        encoded = idna.encode(unquote(host), uts46=True).decode("ascii")
        return visible(
            parts._replace(netloc=f"{userinfo}{at}{encoded}{port}").geturl()
        )
    except ValueError:
        # Not an address anything can follow (a bad port or host label):
        # every character outside ASCII is printed as its code.
        return url.encode("unicode_escape").decode("ascii")


def _marked_breaks(text: str) -> str:
    """Line breaks and tabs printed: HTML shows them as a space."""
    return text.replace("\r", "␍").replace("\n", "⏎").replace("\t", "⇥")


def _shown(text: str) -> str:
    return _marked_breaks(visible(text)) if text else str(_("(empty)"))


def _lines(items: list[str]) -> str:
    return format_html_join("", "<div>{}</div>", ((item,) for item in items))


def _changed_parts(old: str, new: str) -> tuple[list[str], list[str]]:
    """The parts of *old* and of *new* that differ, each with the part
    before and after it, the changed ones marked."""
    before = [part for part in _PARTS.split(old) if part]
    after = [part for part in _PARTS.split(new) if part]
    # ``autojunk`` stays on: a text of many repeated parts (blank lines)
    # otherwise takes the page tens of seconds to compare. It may mark more
    # than the least that changed, never less.
    matcher = SequenceMatcher(None, before, after)
    removed: list[str] = []
    added: list[str] = []
    for group in matcher.get_grouped_opcodes(1):
        for side, mark in (
            (removed, "<del>{}</del>"),
            (added, "<ins>{}</ins>"),
        ):
            if side:
                side.append("…")
            for tag, i1, i2, j1, j2 in group:
                parts = before[i1:i2] if side is removed else after[j1:j2]
                side.extend(
                    format_html("{}", visible(part))
                    if tag == "equal"
                    else format_html(mark, _marked_breaks(visible(part)))
                    for part in parts
                )
    return removed, added


def _with_addresses(
    parts: list[str], whole: str, title: Any, urls: list[str]
) -> str:
    """The changed *parts* of the text *whole* and the addresses that go
    with them."""
    text = _lines(parts) if whole else str(_("(empty)"))
    if not urls:
        return text
    return format_html(
        "{}<p><strong>{}</strong><br>{}</p>",
        text,
        title,
        _lines([_ascii_address(url) for url in urls]),
    )


def _texts(proposed: str, now: str) -> tuple[str, str]:
    """A proposed text and the current one, as the two cells show them."""
    if proposed == now:
        return _shown(proposed), str(_("(the same)"))
    long = any(
        len(text) > _LONG_TEXT or "<" in text for text in (proposed, now)
    )
    if not long:
        return _shown(proposed), _shown(now)
    removed, added = _changed_parts(now, proposed)
    old_urls, new_urls = _addresses(now), _addresses(proposed)
    return (
        _with_addresses(
            added,
            proposed,
            _("Addresses added:"),
            [url for url in new_urls if url not in old_urls],
        ),
        _with_addresses(
            removed,
            now,
            _("Addresses removed:"),
            [url for url in old_urls if url not in new_urls],
        ),
    )


def _relation(field: Any) -> PrimaryKeyRelatedField | None:
    """The relation *field* holds one or a list of, if it holds any."""
    if isinstance(field, ListField):
        field = field.child
    return field if isinstance(field, PrimaryKeyRelatedField) else None


def _named(obj: Any) -> str:
    """A related object by its name and its id: two products can share a
    name."""
    return f"{visible(str(obj))} ({obj.pk})"


def _picture(url: str, caption: str) -> str:
    return format_html(
        '<img src="{}" alt="" style="max-height: 8rem"><br>{}', url, caption
    )


def _amount(field: DecimalField, value: Any) -> str:
    """An amount with its field's decimals: a proposal stores it as a JSON
    number, which drops them."""
    return f"{Decimal(str(value)):.{field.decimal_places}f}"


def _plain(value: Any) -> str:
    """A value that is no text and no relation."""
    if value is None or value in ([], {}):
        return str(_("(empty)"))
    if isinstance(value, bool):
        return str(_("Yes") if value else _("No"))
    return visible(
        json.dumps(
            value, cls=DjangoJSONEncoder, sort_keys=True, ensure_ascii=False
        )
    )


def _proposed_cell(field: Any, stored: Any, validated: Any) -> str:
    """A related object by its name and id (an image shown), a list of them
    by theirs; any other value as the proposal stored it."""
    if isinstance(field, ChoiceField):
        return str(field.choices.get(stored, stored))
    if isinstance(field, DecimalField) and stored is not None:
        return _amount(field, stored)
    relation = _relation(field)
    if relation is None or validated in (None, []):
        return _shown(stored) if isinstance(stored, str) else _plain(stored)
    if isinstance(field, ListField):
        return ", ".join(_named(item) for item in validated)
    if isinstance(validated, MediaAsset):
        return _picture(validated.file.url, _named(validated))
    return _named(validated)


def _current_cell(field: Any, value: Any) -> str:
    """A value the change would overwrite. An integer of a relation is an
    id, named as the proposed one is; an image's is its file."""
    if isinstance(field, LabelledChoiceField):
        return str(field.labels.get(value, value))
    if isinstance(field, ChoiceField) and value is not None:
        return str(field.choices.get(value, value))
    if isinstance(field, DecimalField) and value is not None:
        return _amount(field, value)
    relation = _relation(field)
    ids = value if isinstance(value, list) else [value]
    if relation is not None and value not in (None, "", []):
        queryset = relation.get_queryset()
        assert queryset is not None  # a relation an action writes to
        model = queryset.model
        if model is MediaAsset and isinstance(value, str):
            return _picture(default_storage.url(value), visible(value))
        if all(isinstance(pk, int) for pk in ids):
            # Not the field's own queryset: what is there now may be
            # something the input would no longer accept (a tag switched
            # off since).
            found = model._default_manager.in_bulk(ids)
            return ", ".join(
                _named(found[pk]) if pk in found else str(pk) for pk in ids
            )
    if value == "":
        return str(_("(empty)"))
    return visible(value) if isinstance(value, str) else _plain(value)


def _rows(
    fields: Any,
    proposed: dict[str, Any],
    validated: dict[str, Any],
    now: Mapping[str, Any],
    under: str = "",
) -> Iterator[tuple[str, str, str]]:
    """One row per value: a nested input (the texts of each language) is
    shown field by field, not as one blob."""
    for name, field in fields.items():
        if name not in proposed:
            continue
        label = f"{under}{field.label or name}"
        value = proposed[name]
        if isinstance(field, Serializer) and isinstance(value, Mapping):
            yield from _rows(
                field.fields,
                value,
                validated.get(name, {}),
                now.get(name, {}),
                f"{label} / ",
            )
        elif name not in now:
            yield (
                label,
                _proposed_cell(field, value, validated.get(name)),
                _NOT_READ,
            )
        elif isinstance(field, CharField):
            yield (label, *_texts(value, str(now[name] or "")))
        else:
            yield (
                label,
                _proposed_cell(field, value, validated.get(name)),
                _current_cell(field, now[name]),
            )


def _published(value: StrOrPromise | FieldFile) -> str:
    """A value the change puts before shoppers: an image shown, a text whole
    with every address in it, since nobody may have read it yet."""
    if isinstance(value, FieldFile):
        return _picture(value.url, visible(str(value)))
    value = str(value)
    text = _shown(value)
    if not (urls := _addresses(value)):
        return text
    return _with_addresses([text], value, _("Addresses:"), urls)


def read_proposal(action_: Action, proposed: dict[str, Any]) -> Proposal:
    """The stored input of a waiting proposal, beside what is there now.

    The input is validated, as applying it would, to name related objects.
    One that no longer validates, or an action that no longer applies to its
    target (``current_state`` refuses), is shown without current values and
    with why, and without effects: it will have none. ``current_state`` locks the rows it reads, so it is read in a
    transaction of its own.
    """
    serializer = action_.input_serializer(data=proposed)
    valid = serializer.is_valid()
    validated = serializer.validated_data if valid else {}
    now: Mapping[str, Any] = {}
    published: list[tuple[str, str, str]] = []
    refusal: str | None = None
    if not valid:
        refusal = refusal_text(
            APIException(serializer.errors), serializer.fields
        )
    elif action_.current_state is not None:
        try:
            with transaction.atomic():
                now = action_.current_state(validated)
                if action_.publishes is not None:
                    published = [
                        (str(label), _published(value), str(_NOT_SHOWN))
                        for label, value in action_.publishes(validated)
                    ]
        except APIException as error:
            refusal = refusal_text(error, serializer.fields)
    effects = (
        [visible(str(line)) for line in action_.effects(validated)]
        if valid and refusal is None and action_.effects is not None
        else []
    )
    return Proposal(
        [*_rows(serializer.fields, proposed, validated, now), *published],
        refusal,
        effects,
    )
