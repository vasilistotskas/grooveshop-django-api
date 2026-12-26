from django.urls import path

from forms.views import FormAnswerView

urlpatterns = [
    path("forms/answers", FormAnswerView.as_view(), name="form-answers"),
]
