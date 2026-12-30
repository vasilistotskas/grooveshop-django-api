"""What the builder refuses, with the stable code a client branches on.

Every error body is ``{detail, code, ...extra}`` (``docs/error-contract.md``).
The extra keys are plain JSON (a revision is a number, not a string), so
``detail`` is set after ``APIException`` has run, which would otherwise
turn every value into a message.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django.utils.translation import gettext_lazy as _
from rest_framework import status
from rest_framework.exceptions import APIException

from core.utils.i18n import active_language_code


class BuilderError(APIException):
    status_code = status.HTTP_400_BAD_REQUEST
    default_code = "invalid"
    default_detail = _("The request could not be processed.")

    def __init__(
        self,
        detail: Any = None,
        *,
        code: str | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(detail, code)
        message = self.detail if isinstance(self.detail, str) else detail
        self.detail = {  # ty: ignore[invalid-assignment]
            "detail": str(message),
            "code": code or self.default_code,
            **extra,
        }


#: Why a change is refused while the storefront does not answer: the API's
#: 503 below and an admin form's field error say the same.
STOREFRONT_UNAVAILABLE_MESSAGE = _(
    "The storefront cannot be reached, so the change cannot be checked. "
    "Try again in a moment."
)


class StorefrontUnavailableError(BuilderError):
    """No catalogue to check the save against, so nothing is saved."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "storefront_unavailable"
    default_detail = STOREFRONT_UNAVAILABLE_MESSAGE


class InvalidCatalogueError(BuilderError):
    """The storefront's catalogue contradicts itself (a contrast rule that
    points at no colour): nothing can be judged against it."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "invalid_catalogue"
    default_detail = _(
        "The storefront's catalogue is not valid, so the change cannot be "
        "checked. Try again in a moment."
    )


class RevisionConflict(BuilderError):
    status_code = status.HTTP_409_CONFLICT
    default_code = "revision_conflict"
    default_detail = _(
        "Someone else changed this document since you opened it."
    )


class AssistantIsTheEditors(BuilderError):
    """An AI app's save said it was kept from the editor's assistant. Its
    writes are credited to the app already; the flag is a person's."""

    status_code = status.HTTP_400_BAD_REQUEST
    default_code = "assistant_not_for_apps"
    default_detail = _(
        "An AI app's save is credited to the app; only a person keeps a "
        "change from the editor's assistant."
    )


class AgentCannotPublish(BuilderError):
    """An AI app asked for what only a person may do: publish, schedule,
    roll back or delete a page. A 403, never a 401: the agent gateway reads
    a 401 as "connect again"."""

    status_code = status.HTTP_403_FORBIDDEN
    default_code = "agent_cannot_publish"
    default_detail = _(
        "An AI app can only edit drafts. Ask a store admin or owner to "
        "publish them."
    )


class AgentCannotChangeMedia(BuilderError):
    """An AI app asked to upload, import, change or delete an image of the
    media library, which it may only read. A 403, like
    :class:`AgentCannotPublish`."""

    status_code = status.HTTP_403_FORBIDDEN
    default_code = "agent_cannot_change_media"
    default_detail = _(
        "An AI app can only look at the media library. Ask a store admin or "
        "owner to add, change or delete images."
    )


class PreconditionRequired(BuilderError):
    status_code = status.HTTP_428_PRECONDITION_REQUIRED
    default_code = "precondition_required"
    default_detail = _("Send the revision you are changing in If-Match.")


class InvalidLinkTargets(BuilderError):
    default_code = "invalid_link_targets"
    default_detail = _("The ids to resolve are not valid.")


class InvalidKind(BuilderError):
    default_code = "invalid_kind"
    default_detail = _("The kind of document is not valid.")


class InvalidLinkSearch(BuilderError):
    default_code = "invalid_link_search"
    default_detail = _("The link search is not valid.")


class InvalidBrainSearch(BuilderError):
    default_code = "invalid_brain_search"
    default_detail = _("The search parameters are not valid.")


class InvalidReviewSummary(BuilderError):
    default_code = "invalid_review_summary"
    default_detail = _("The review summary parameters are not valid.")


class SearchUnavailable(BuilderError):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "search_unavailable"
    default_detail = _(
        "Search is temporarily unavailable. Try again in a moment."
    )


class NotFoundError(BuilderError):
    status_code = status.HTTP_404_NOT_FOUND
    default_code = "not_found"
    default_detail = _("Not found.")


@dataclass(frozen=True, slots=True)
class Issue:
    """One thing wrong with a document: where, what kind, and a sentence.

    ``path`` is a JSON pointer into what the client sent (``/sections/
    hero_1/settings/title``); ``document`` names the document when a
    publish checks several.
    """

    path: str
    code: str
    message: str
    document: str | None = None
    params: dict[str, str] | None = None

    def as_dict(self) -> dict[str, Any]:
        """The one wire shape of a problem (``PublishProblemSerializer``):
        every key is always present, ``document`` and ``params`` are ``null``
        when there are none, because the storefront's generated schema
        requires ``document``. ``tests/integration/builder/
        test_response_contract.py`` holds this equal to the serializer."""
        return {
            "path": self.path,
            "code": self.code,
            "message": self.message,
            "document": self.document,
            "params": self.params,
        }


#: The sentences of the problems a scheduled publish can be left with, by
#: code. The message is written when the sweep runs, in whatever language
#: that process has; the email re-reads it from the code and the params in
#: the language it is sent in (``message_for``). ``<code>:<kind>`` is the
#: sentence of one kind of target, where the shared one would not help.
FAILURE_MESSAGES = {
    "reference_not_found": _(
        "%(kind)s %(target)s does not exist in this store."
    ),
    "reference_not_found:window": _(
        "The window this button opens is not on this page, or the button "
        "stands inside it. Choose another window for the button."
    ),
    "document_gone": _("%(key)s no longer exists."),
    "unknown_block_type": _("This store has no block called %(type)s."),
    "nothing_to_publish": _("Nothing has changed since the last release."),
    "insufficient_contrast": _(
        "The colour pair “%(label)s” has a contrast of %(ratio)s:1, "
        "below the required %(min)s:1."
    ),
    "anchor_missing": _(
        "The %(type)s section is missing: it is what this page is for."
    ),
    "anchor_hidden": _(
        "The %(type)s section cannot be hidden: it is what this page is for."
    ),
    "anchor_repeated": _(
        "The %(type)s section is what this page is for and can be on it "
        "only once."
    ),
}

#: The same about a section group (``params["template"]`` is its key): its
#: working part is every page's, not what one page is for.
GROUP_MESSAGES = {
    "anchor_missing": _(
        "The %(type)s section is missing: every page of the store needs it."
    ),
    "anchor_hidden": _(
        "The %(type)s section cannot be hidden: every page of the store "
        "needs it."
    ),
    "anchor_repeated": _(
        "The %(type)s section is on every page of the store and can be here "
        "only once."
    ),
}


def per_language(name: str, language: str) -> str:
    """The key of a param written once per language (``label-el``): a name
    the catalogue gives in every language, held so that the sentence can be
    worded again in whichever language reads it (``message_for``)."""
    return f"{name}-{language}"


def _in_active_language(params: dict[str, str]) -> dict[str, str]:
    """*params* with each per-language param also under its bare name, in
    the active language."""
    suffix = per_language("", active_language_code())
    return params | {
        key.removesuffix(suffix): value
        for key, value in params.items()
        if key.endswith(suffix)
    }


def message_for(code: str, params: dict[str, str] | None, fallback: str) -> str:
    """The sentence for *code* in the active language, else *fallback*."""
    given = params or {}
    messages = (
        GROUP_MESSAGES
        if given.get("template", "").startswith("group:")
        and code in GROUP_MESSAGES
        else FAILURE_MESSAGES
    )
    template = messages.get(f"{code}:{given.get('kind')}") or messages.get(code)
    if template is None or (params is None and "%(" in str(template)):
        return fallback
    return str(template) % _in_active_language(given)


class DocumentInvalid(BuilderError):
    default_code = "invalid_document"
    default_detail = _("The document has problems that must be fixed first.")

    def __init__(self, issues: list[Issue]) -> None:
        super().__init__(errors=[issue.as_dict() for issue in issues])
        self.issues = issues
