from django.urls import path

from b2b.views import B2BViewSet

app_name = "b2b"

urlpatterns = [
    path(
        "b2b/profile",
        B2BViewSet.as_view({"get": "profile", "put": "submit_profile"}),
        name="b2b-profile",
    ),
    path(
        "b2b/prices",
        B2BViewSet.as_view({"get": "prices"}),
        name="b2b-prices",
    ),
]
