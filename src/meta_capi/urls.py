from django.urls import path

from meta_capi.views import view_content

urlpatterns = [
    path(
        "meta-capi/view-content",
        view_content,
        name="meta-capi-view-content",
    ),
]
