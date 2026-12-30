"""The inside-the-article slot marker button is on the blog post body only.

Staff place ``<div data-builder-slot="blog-post-middle"></div>`` from the
``BlogPost`` admin body editor; other rich-text fields (product and
category descriptions, content pages, author bio, payment instructions)
keep the default TinyMCE config without that button.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import TypedDict

import pytest
from django import forms
from django.conf import settings
from django.contrib.admin.sites import site
from django.contrib.staticfiles import finders
from django.test import RequestFactory, override_settings

from blog.admin.body import BlogPostBodyTinyMCE
from blog.models.author import BlogAuthor
from blog.models.post import BlogPost
from core.utils.sanitize import BLOG_POST_MIDDLE_SLOT, BUILDER_SLOT_ATTR
from page_config.models import ContentPage
from pay_way.models import PayWay
from product.models.category import ProductCategory
from product.models.product import Product

pytestmark = pytest.mark.django_db


def _staff_request():
    request = RequestFactory().get("/admin/")
    request.user = SimpleNamespace(
        is_active=True,
        is_staff=True,
        is_superuser=True,
        has_perm=lambda *_args, **_kwargs: True,
        has_module_perms=lambda *_args, **_kwargs: True,
    )
    return request


class _MceConfig(TypedDict, total=False):
    toolbar: str
    setup: str
    content_style: str


def _widget_config(model, field_name: str) -> tuple[forms.Widget, _MceConfig]:
    model_admin = site._registry[model]
    form_class = model_admin.get_form(_staff_request())
    widget = form_class.base_fields[field_name].widget
    config = widget.get_mce_config({"id": f"id_{field_name}"})
    return widget, config


def test_blog_post_body_config_has_the_slot_marker_button():
    widget, config = _widget_config(BlogPost, "body")

    assert isinstance(widget, BlogPostBodyTinyMCE)
    assert BlogPostBodyTinyMCE.BUTTON_NAME in config["toolbar"].split()
    assert config["setup"] == BlogPostBodyTinyMCE.SETUP_FN
    assert (
        f'div[{BUILDER_SLOT_ATTR}="{BLOG_POST_MIDDLE_SLOT}"]'
        in config["content_style"]
    )
    assert "--gs-blog-slot-label" in config["content_style"]
    assert "Θέση ενότητας" not in config["content_style"]


def test_slot_placeholder_is_painted_from_the_admin_palette():
    palette = {"50": "#fafaf0", "600": "#0a0b0c", "800": "#0d0e0f"}
    unfold = {
        **settings.UNFOLD,
        "COLORS": {
            **settings.UNFOLD["COLORS"],
            "primary": {**settings.UNFOLD["COLORS"]["primary"], **palette},
        },
    }

    with override_settings(UNFOLD=unfold):
        _widget, config = _widget_config(BlogPost, "body")

    selector = f'div[{BUILDER_SLOT_ATTR}="{BLOG_POST_MIDDLE_SLOT}"]'
    rule = next(
        part
        for part in config["content_style"].split("}")
        if part.strip().startswith(selector) and "::before" not in part
    )
    assert f"border: 2px dashed {palette['600']};" in rule
    assert f"background: {palette['50']};" in rule
    assert f"color: {palette['800']};" in rule


def test_blog_post_body_media_loads_slot_script_before_init():
    widget, _config = _widget_config(BlogPost, "body")
    scripts = widget.media.render_js()

    order = [
        next(i for i, tag in enumerate(scripts) if f'{name}"' in tag)
        for name in (
            "admin/js/tinymce_blog_slot.js",
            "tinymce/tinymce.min.js",
            "tinymce/langs/el.js",
            "admin/js/tinymce_i18n_el.js",
            "django_tinymce/init_tinymce.js",
        )
    ]
    assert order == sorted(order)


@pytest.mark.parametrize(
    ("model", "field_name"),
    [
        (Product, "description"),
        (ProductCategory, "description"),
        (ContentPage, "body"),
        (BlogAuthor, "bio"),
        (PayWay, "instructions"),
    ],
)
def test_other_rich_text_fields_do_not_have_the_slot_marker_button(
    model, field_name
):
    widget, config = _widget_config(model, field_name)

    assert not isinstance(widget, BlogPostBodyTinyMCE)
    assert BlogPostBodyTinyMCE.BUTTON_NAME not in config.get("toolbar", "")
    assert config.get("setup") != BlogPostBodyTinyMCE.SETUP_FN
    assert BUILDER_SLOT_ATTR not in config.get("content_style", "")


def test_greek_tinymce_pack_translates_the_slot_marker_label():
    path = finders.find("admin/js/tinymce_i18n_el.js")
    assert path is not None
    source = Path(path).read_text(encoding="utf-8")
    entries = dict(re.findall(r"'([^']+)': '([^']+)'", source))

    assert (
        entries["Place of the inside-the-article section"]
        == "Θέση ενότητας μέσα στο άρθρο"
    )
    assert (
        entries[
            "The place of the inside-the-article section needs text above and "
            "below it. Put the cursor in a paragraph that has more text after "
            "it."
        ]
        == "Η θέση της ενότητας μέσα στο άρθρο χρειάζεται κείμενο από πάνω "
        "και από κάτω. Βάλτε τον κέρσορα σε μια παράγραφο που έχει κι άλλο "
        "κείμενο μετά."
    )
