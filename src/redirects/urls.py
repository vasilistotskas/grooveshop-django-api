from django.urls import path

from redirects.views import public_redirects

app_name = "redirects"

urlpatterns = [
    path("redirects", public_redirects, name="redirect-map"),
]
