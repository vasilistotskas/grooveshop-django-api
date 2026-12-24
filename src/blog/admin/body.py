from django import forms
from django.conf import settings
from tinymce.widgets import AdminTinyMCE
from unfold.settings import get_config

from core.utils.sanitize import BLOG_POST_MIDDLE_SLOT, BUILDER_SLOT_ATTR


class BlogPostBodyTinyMCE(AdminTinyMCE):
    """TinyMCE widget for ``BlogPostTranslation.body`` with the button
    that places the inside-the-article section marker."""

    BUTTON_NAME = "blog_slot_marker"
    SETUP_FN = "grooveshopBlogSlotSetup"

    @staticmethod
    def content_style() -> str:
        """The placeholder's style, painted from the admin palette.

        The style lives inside TinyMCE's iframe, where Unfold's CSS
        variables do not exist, so the values come from
        ``UNFOLD["COLORS"]["primary"]``. Border 600 on the page's white,
        and text 800 on the 50 background (9:1 with the shipped palette,
        above WCAG AA's 4.5:1 for the 0.875rem semibold label).
        """
        primary = get_config()["COLORS"]["primary"]
        selector = f'div[{BUILDER_SLOT_ATTR}="{BLOG_POST_MIDDLE_SLOT}"]'
        return (
            f"{selector} {{"
            " display: flex; align-items: center; justify-content: center;"
            " min-height: 2.5rem; margin: 1rem 0; padding: 0.5rem 1rem;"
            f" border: 2px dashed {primary['600']}; border-radius: 0.375rem;"
            f" background: {primary['50']}; color: {primary['800']};"
            " font-size: 0.875rem; font-weight: 600;"
            " user-select: none; cursor: default;"
            " }"
            f" {selector}::before {{"
            " content: var(--gs-blog-slot-label,"
            ' "Place of the inside-the-article section");'
            " }"
        )

    def __init__(self, content_language=None, attrs=None, mce_attrs=None):
        merged = dict(mce_attrs or {})
        base_toolbar = settings.TINYMCE_DEFAULT_CONFIG.get("toolbar", "")
        merged.setdefault("toolbar", f"{base_toolbar} | {self.BUTTON_NAME}")
        merged.setdefault("setup", self.SETUP_FN)
        base_style = settings.TINYMCE_DEFAULT_CONFIG.get("content_style", "")
        merged.setdefault(
            "content_style",
            f"{base_style}\n{self.content_style()}".strip(),
        )
        super().__init__(
            content_language=content_language, attrs=attrs, mce_attrs=merged
        )

    def _media(self):
        return forms.Media(js=["admin/js/tinymce_blog_slot.js"]) + super().media

    media = property(_media)
