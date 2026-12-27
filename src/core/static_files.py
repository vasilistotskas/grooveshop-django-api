"""Static files as the development server serves them, from the source."""

from __future__ import annotations

from django.contrib.staticfiles import finders
from django.contrib.staticfiles.storage import StaticFilesStorage


class SourceStaticFilesStorage(StaticFilesStorage):
    """Refuses to link a file that is not there, as production's
    ``ManifestStaticFilesStorage`` does.

    Django's own gives any name an address, so a stylesheet nobody built is a
    404 in the browser and an admin without its styles.
    """

    def url(self, name: str | None) -> str:
        if name is not None and finders.find(name) is None:
            raise FileNotFoundError(
                f"There is no static file {name!r}. The project's stylesheet "
                "is built, not committed: run `npm ci`, then `npm run build`."
            )
        return super().url(name)
