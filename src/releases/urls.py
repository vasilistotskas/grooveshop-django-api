from django.urls import path

from releases.views import internal_releases_sync

app_name = "releases"

urlpatterns = [
    path(
        "internal/releases/sync",
        internal_releases_sync,
        name="internal-releases-sync",
    ),
]
