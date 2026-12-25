"""The production gunicorn configuration, read by gunicorn's own loader."""

from __future__ import annotations

from pathlib import Path

from django.conf import settings
from gunicorn.app.base import Application


class ConfigOnly(Application):
    """Gunicorn's own loading of a config file, without a server."""

    def load_config(self):
        self.load_config_from_file(
            str(Path(settings.BASE_DIR) / "gunicorn.conf.py")
        )

    def load(self):
        raise AssertionError("no app is loaded here")
