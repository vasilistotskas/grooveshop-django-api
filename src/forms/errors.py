"""Why an answer is not taken, with the stable code the storefront branches
on (``docs/builder/forms.md``). What is wrong with one field is a validation
error, by the field's id (``forms.values``)."""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from rest_framework import status
from rest_framework.exceptions import APIException


class FormNotFound(APIException):
    """No visitor was ever served this form: the page is not published, the
    version is a draft or a preview, or it shows no such form."""

    status_code = status.HTTP_404_NOT_FOUND
    default_code = "form_not_found"
    default_detail = _("This form does not exist.")


class FormChanged(APIException):
    """The form was replaced too long ago to answer its old version."""

    status_code = status.HTTP_409_CONFLICT
    default_code = "form_changed"
    default_detail = _(
        "This form has changed since you opened it. Load the page again and "
        "send it once more."
    )


class FormClosed(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "form_closed"
    default_detail = _("This form takes no answers at the moment.")


class AnswerTooLarge(APIException):
    status_code = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    default_code = "answer_too_large"
    default_detail = _("The answers are too long. Shorten them and try again.")


class AnswersFull(APIException):
    """The store keeps as many answers as it may. Nothing is dropped to make
    room: an answer is the store's to delete."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "form_answers_full"
    default_detail = _(
        "The store cannot take more answers right now. Please contact it "
        "another way."
    )

    def __init__(self, *, suspected_spam: bool) -> None:
        super().__init__()
        self.suspected_spam = suspected_spam
