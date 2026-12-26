import uuid

import factory

from devtools.factories import ModelFactory
from forms.display import search_text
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

    search_text = factory.LazyAttribute(
        lambda answer: search_text(
            form_name=answer.form_name,
            path=answer.path,
            email=answer.email,
            answers=answer.answers,
        )
    )

    class Meta:
        model = FormAnswer
