from django.urls import path

from contact.views import (
    ContactAttachmentUploadView,
    ContactCreateView,
    FeedbackCreateView,
)

# No format suffixes (a `.json` ending and the like): each route has one
# spelling, the one the ingress and the storefront proxy name.
urlpatterns = [
    path("contact", ContactCreateView.as_view(), name="contact"),
    path(
        "contact/attachment",
        ContactAttachmentUploadView.as_view(),
        name="contact-attachment",
    ),
    path("feedback", FeedbackCreateView.as_view(), name="feedback"),
]
