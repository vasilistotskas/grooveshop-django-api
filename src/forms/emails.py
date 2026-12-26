"""The email about an answer to a form of a store's page.

It goes to the store's own inboxes and to no address a page names: a page's
settings are public and an AI app may write them, so an address there would let
one send a stranger mail with a visitor's words in it. For the same reason
nothing is sent to the visitor, whose address is whatever was typed.
``emails.EmailsConfig`` imports this module at boot; ``forms.answering``
chooses when to send.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django import urls
from django.conf import settings
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop

from core.utils.tenant_urls import get_tenant_api_base_url
from emails.declare import staff_email
from emails.types import RenderEnv
from forms.display import answered
from forms.models import FormAnswer


@dataclass(frozen=True, slots=True)
class FormAnswerNotice:
    """An answer, and whether it is the last one mailed for now
    (``FORM_ANSWER_EMAILS_PER_HOUR``)."""

    answer: FormAnswer
    is_last: bool


def _context(notice: FormAnswerNotice, env: RenderEnv) -> dict[str, Any]:
    answer = notice.answer
    return {
        "form": answer.form_name,
        "answer": answer,
        "answers": answered(answer.answers),
        "is_last": notice.is_last,
        "emails_per_hour": settings.FORM_ANSWER_EMAILS_PER_HOUR,
        "admin_url": get_tenant_api_base_url()
        + urls.reverse("admin:forms_formanswer_change", args=[answer.pk]),
    }


def _visitor(notice: FormAnswerNotice) -> list[str]:
    """``Reply-To``: the address in the form's email field, checked when the
    answer was taken (``forms.values``)."""
    return [notice.answer.email] if notice.answer.email else []


def _sample(env: RenderEnv) -> FormAnswerNotice:
    return FormAnswerNotice(
        answer=FormAnswer(
            pk=128,
            form_name="Quote request",
            path="/quote",
            email="customer@example.com",
            answers=[
                {
                    "id": "name",
                    "type": "input",
                    "label": "Your name",
                    "value": "Nikos Georgiou",
                },
                {
                    "id": "email",
                    "type": "input",
                    "label": "Email",
                    "value": "customer@example.com",
                },
                {
                    "id": "call",
                    "type": "checkbox",
                    "label": "Call me",
                    "value": True,
                },
            ],
        ),
        is_last=False,
    )


staff_email(
    "team.form_answer",
    title=_("Answer to a form"),
    description=_(
        "Tells the store's staff that someone sent a form you made in the "
        "Page Builder."
    ),
    templates="emails/forms/form_answer",
    subject=gettext_noop("New answer to the form {form}"),
    build_context=_context,
    sample=_sample,
    reply_to=_visitor,
)
