from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class VideosConfig(AppConfig):
    """The YouTube videos a store's texts embed: which ones, whether each is
    Made For Kids, and what YouTube says about it.

    Models and entry points: ``docs/app-map.md``. Read
    ``docs/youtube-videos.md``.
    """

    name = "videos"
    verbose_name = _("Videos")

    def ready(self) -> None:
        from . import signals

        signals.connect()
