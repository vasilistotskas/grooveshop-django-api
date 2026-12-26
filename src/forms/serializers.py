import re
from typing import Any

from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from builder.localization import resolve_locale
from builder.storefront import NODE_ID_MAX_LENGTH
from forms.answering import Submission

#: What a page's address may hold: no query, which can carry a key of the
#: visitor's, no fragment, no white space, no control character.
_PATH_CHARACTER = r"[^?#\s\x00-\x08\x0e-\x1f\x7f]"
_PATH = rf"\A/(?!/){_PATH_CHARACTER}*\Z"
_PATH_MAX_LENGTH = 500
_NODE_ID = rf"\A[A-Za-z0-9_-]{{1,{NODE_ID_MAX_LENGTH}}}\Z"
#: More than any page's fields; a longer list is no form of ours.
MOST_VALUES = 500


@extend_schema_field(
    {
        "type": "object",
        "additionalProperties": {
            "oneOf": [
                {"type": "string"},
                {"type": "number"},
                {"type": "boolean"},
                {"type": "array", "items": {"type": "string"}},
                {
                    "type": "object",
                    "properties": {
                        "start": {"type": "string"},
                        "end": {"type": "string"},
                    },
                    "required": ["start", "end"],
                },
            ],
            "nullable": True,
        },
    }
)
class _ValuesField(serializers.DictField):
    """``{field id: answer}``. What each answer may be is the form's to say
    (``forms.values``)."""


@extend_schema_field(
    {
        "type": "string",
        "minLength": 1,
        "maxLength": _PATH_MAX_LENGTH,
        "pattern": rf"^/(?!/){_PATH_CHARACTER}*$",
    }
)
class _PathField(serializers.RegexField):
    """A page's path. Its pattern is stated for the schema as it is written
    here: drf-spectacular writes a control character's escape in its longer
    form, and the storefront's generator puts the character itself in its
    place."""


class FormAnswerSerializer(serializers.Serializer):
    """A form of a page, as a visitor sent it."""

    answer_id = serializers.UUIDField(
        help_text=_(
            "Made by the page when the form is opened and kept until it is "
            "sent: the same one twice is one answer."
        )
    )
    document = serializers.CharField(
        max_length=80, help_text=_("The key of the published document.")
    )
    version = serializers.IntegerField(
        min_value=1,
        max_value=2_147_483_647,
        help_text=_("The version of the document the page was drawn from."),
    )
    form = serializers.RegexField(
        _NODE_ID, help_text=_("The id of the form's block.")
    )
    locale = serializers.CharField(
        max_length=10, help_text=_("The language the page was drawn in.")
    )
    path = _PathField(
        _PATH,
        max_length=_PATH_MAX_LENGTH,
        help_text=_("The path of the page, without its query."),
    )
    values = _ValuesField(
        help_text=_(
            "The answers by the id of their field's block; a choice is the "
            "id of its option."
        )
    )
    trap = serializers.CharField(
        allow_blank=True,
        trim_whitespace=False,
        max_length=1000,
        help_text=_(
            "What the field that visitors do not see holds: empty, unless a "
            "program filled it in."
        ),
    )

    def validate_values(self, sent: dict[str, Any]) -> dict[str, Any]:
        if len(sent) > MOST_VALUES:
            raise serializers.ValidationError(
                _("Too many answers."), code="max_length"
            )
        # A refusal names a field by its id, so none is repeated that is no id.
        if not all(re.match(_NODE_ID, field_id) for field_id in sent):
            raise serializers.ValidationError(
                _("Not a valid id of a field."), code="invalid"
            )
        return sent

    def submission(self) -> Submission:
        sent = self.validated_data
        return Submission(
            answer_id=sent["answer_id"],
            document=sent["document"],
            version=sent["version"],
            form=sent["form"],
            locale=resolve_locale(sent["locale"]),
            path=sent["path"],
            values=sent["values"],
            trapped=bool(sent["trap"]),
        )


class FormAnswerTakenSerializer(serializers.Serializer):
    answer_id = serializers.UUIDField()
