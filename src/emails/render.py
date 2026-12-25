"""Rendering one email: the subject and both bodies, in one language.

The only place that turns an :class:`EmailType` and an object into text, so
the sent mail and the admin preview cannot differ.
"""

from __future__ import annotations

import logging
import unicodedata
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from string import Formatter

from django.db import connection
from django.template import Context
from django.template.backends.django import Template as DjangoTemplate
from django.template.loader import get_template
from django.utils import translation
from django.utils.translation import gettext
from django_tenants.utils import get_public_schema_name, schema_context

from core.utils.email_context import build_email_context
from emails.types import (
    SUBJECT_MAX_LENGTH,
    EmailType,
    Owner,
    RenderEnv,
    subject_fields,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RenderedEmail:
    subject: str
    text: str
    html: str
    language: str
    #: What the templates were rendered with, for the admin preview.
    context: Mapping[str, object]


@contextmanager
def owner_schema(email_type: EmailType) -> Generator[None]:
    """The schema *email_type* is read and sent under: ``public`` for the
    platform's own mail, whatever store is bound, so the platform's name,
    logo and contact address brand it; the bound store's otherwise.

    ``send_email`` and :func:`render` both enter it, so the admin preview
    of a platform type shows the mail that is sent.
    """
    if (
        email_type.owner is Owner.PLATFORM
        and connection.schema_name != get_public_schema_name()
    ):
        with schema_context(get_public_schema_name()):
            yield
    else:
        yield


def clean_header_text(
    value: str, *, max_length: int = SUBJECT_MAX_LENGTH
) -> str:
    """*value* made safe for a header: every whitespace run (a CR or LF
    included) becomes one space, the control characters left go, and the
    length is capped. A store-written product or company name in a subject
    can then neither break the header nor start another."""
    collapsed = " ".join(value.split())
    return "".join(
        char for char in collapsed if unicodedata.category(char) != "Cc"
    )[:max_length].rstrip()


def format_subject(template: str, values: Mapping[str, object]) -> str:
    """*template* with its named fields replaced by ``str(values[name])``.

    Nothing is evaluated: a field is looked up by name and stringified, so
    a template can never traverse an object. A name missing from *values*
    raises ``KeyError`` (a builder bug); a template with anything but plain
    named fields raises ``ValueError`` (``types.subject_fields``).
    """
    subject_fields(template)
    return "".join(
        literal if field is None else literal + str(values[field])
        for literal, field, _spec, _conversion in Formatter().parse(template)
    )


def _translated_subject(email_type: EmailType) -> str:
    """The subject's translation, or its msgid when the translation cannot
    be trusted.

    A deliberate, narrow exception to the no-fallback rule: the msgid is
    checked when the type is built, but a msgstr can be edited later (the
    .po, the Rosetta overlay), and one bad translation must not stop an
    email. A msgstr with an invalid field, or one the msgid does not have,
    is logged and replaced by the msgid.
    """
    translated = gettext(email_type.subject)
    try:
        if not subject_fields(translated) <= subject_fields(email_type.subject):
            raise ValueError("it names a field the msgid does not")
    except ValueError as error:
        logger.warning(
            "Subject translation of %s ignored: %s",
            email_type.key,
            error,
            extra={"email_type": email_type.key},
        )
        return email_type.subject
    return translated


def render_template(
    name: str, context: Mapping[str, object], *, autoescape: bool
) -> str:
    """One body of an email: *name* rendered with *context*.

    Django escapes every template by default, ``.txt`` ones included, so
    "Building A & B" reached the text part as "Building A &amp; B". The
    plain-text body has no markup to protect and is rendered with
    ``autoescape=False``; the HTML body keeps it on.
    """
    loaded = get_template(name)
    assert isinstance(loaded, DjangoTemplate)
    template = loaded.template
    return template.render(Context(dict(context), autoescape=autoescape))


def render(email_type: EmailType, obj: object, env: RenderEnv) -> RenderedEmail:
    """The email *obj* produces for the recipient and language in *env*.

    The context builder, the subject and both templates all run under the
    recipient's language, so a lazy label in the context and the subject
    resolve in it whatever language the worker was left in.
    """
    with owner_schema(email_type), translation.override(env.language):
        context = build_email_context(
            language=env.language, **email_type.build_context(obj, env)
        )
        subject = clean_header_text(
            format_subject(_translated_subject(email_type), context)
        )
        return RenderedEmail(
            subject=subject,
            text=render_template(
                f"{email_type.templates}.txt", context, autoescape=False
            ),
            html=render_template(
                f"{email_type.templates}.html", context, autoescape=True
            ),
            language=env.language,
            context=context,
        )
