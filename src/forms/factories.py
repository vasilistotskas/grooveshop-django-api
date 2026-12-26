import uuid

import factory

from devtools.factories import ModelFactory
from forms.models import FormAnswer


class FormAnswerFactory(ModelFactory[FormAnswer]):
    answer_id = factory.LazyFunction(uuid.uuid4)
    document_key = "page:quote"
    version_number = 1
    form_id = "form_1"
    form_name = "Quote request"
    purpose = "To answer you."
    locale = "el"
    path = "/quote"
    email = ""
    answers = factory.LazyAttribute(
        lambda answer: [
            {
                "id": "name",
                "type": "input",
                "label": "Your name",
                "value": "Maria P.",
            },
            {
                "id": "email",
                "type": "input",
                "label": "Email",
                "value": answer.email or None,
            },
        ]
    )

    class Meta:
        model = FormAnswer
