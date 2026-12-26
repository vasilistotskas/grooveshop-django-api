from __future__ import annotations

import io

from django.conf import settings
from django.utils.translation import gettext_lazy as _
from djangorestframework_camel_case.render import CamelCaseJSONRenderer
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from core.api.parsers import CamelCaseJSONParser
from core.api.serializers import ErrorResponseSerializer
from core.api.throttling import AnonIpRateThrottle, UserBudgetThrottle
from forms import answering
from forms.errors import AnswerTooLarge
from forms.serializers import (
    FormAnswerSerializer,
    FormAnswerTakenSerializer,
)
from forms.throttles import FormAnswerHourThrottle, FormAnswerThrottle

#: The keys below ``values`` are ids of blocks, the storefront's own, in the
#: request and in the errors that name them: camel-casing would rewrite them.
_OPTIONS = {"ignore_fields": ("values",)}


class FormAnswerParser(CamelCaseJSONParser):
    """Refuses a body no answer of ours needs before it is read as JSON: what
    is kept of one is bounded, and a request adds little to it."""

    json_underscoreize = _OPTIONS

    def parse(self, stream, media_type=None, parser_context=None):
        most = 2 * settings.FORM_ANSWER_MAX_BYTES
        raw = stream.read(most + 1)
        if len(raw) > most:
            raise AnswerTooLarge()
        return super().parse(io.BytesIO(raw), media_type, parser_context)


class FormAnswerRenderer(CamelCaseJSONRenderer):
    json_underscoreize = _OPTIONS


class FormAnswerView(APIView):
    """A visitor sends a form of a page."""

    parser_classes = [FormAnswerParser]
    renderer_classes = [FormAnswerRenderer]
    permission_classes = [AllowAny]
    throttle_classes = [
        AnonIpRateThrottle,
        UserBudgetThrottle,
        FormAnswerThrottle,
        FormAnswerHourThrottle,
    ]

    @extend_schema(
        operation_id="createFormAnswer",
        summary=_("Send a form of a page"),
        description=_(
            "Keeps what a visitor answered to a form of a published page. The "
            "answers are checked against the form as it was published in the "
            "version named: what a field refuses is a 400 whose "
            "`fields.values` names it by the id of its block. The same "
            "`answerId` sent again is answered the same and kept once."
        ),
        tags=["Forms"],
        request=FormAnswerSerializer,
        responses={
            201: FormAnswerTakenSerializer,
            400: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
            409: ErrorResponseSerializer,
            413: ErrorResponseSerializer,
            429: ErrorResponseSerializer,
            503: ErrorResponseSerializer,
        },
    )
    def post(self, request: Request) -> Response:
        serializer = FormAnswerSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        submission = serializer.submission()
        if answering.take(
            submission, request.user if request.user.is_authenticated else None
        ):
            FormAnswerHourThrottle().count(request, self)
        return Response(
            FormAnswerTakenSerializer({"answer_id": submission.answer_id}).data,
            status=status.HTTP_201_CREATED,
        )
