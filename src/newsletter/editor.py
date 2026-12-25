"""The blocks of a campaign as the admin page edits them: one form for each,
with that type's own fields, in the language of the page's tab.

The page posts the blocks in the order they stand (``content-block``, one
``id:type`` each), so moving one needs no numbers. What is written in the other
languages is kept (:meth:`BlocksEditor.content`), and everything is checked
again as the document (``newsletter.blocks``).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, ClassVar

from django import forms
from django.contrib import admin
from django.contrib.admin.widgets import AutocompleteSelectMultiple
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.utils.safestring import SafeString
from django.utils.translation import get_language, gettext
from django.utils.translation import gettext_lazy as _
from tinymce.widgets import AdminTinyMCE
from unfold.widgets import (
    UnfoldAdminSelect2Widget,
    UnfoldAdminSelectWidget,
    UnfoldAdminTextInputWidget,
)

from newsletter.blocks import (
    MAX_PRODUCTS,
    TYPES,
    Block,
    clean_content,
    new_block,
)
from newsletter.coupons import showable_offers
from product.models import Product, ProductImage
from tenant.storage import TenantFileSystemStorage

#: Posted once for each block, in order.
ORDER = "content-block"
#: Posted with the editor, so that a form without it changes no block.
PRESENT = "content-editor"
#: Posted with it: the ``updated_at`` of the campaign the page shows.
SEEN = "content-seen"
_POSTED = re.compile(r"^([A-Za-z0-9_-]{1,32}):([a-z_]+)$")
#: Stands for a new block's id in the copies the page adds.
NEW_ID = "__new__"


class ProductsInOrder(AutocompleteSelectMultiple):
    """Keeps the products in the order they were picked."""

    def optgroups(self, name, value, attr=None):
        groups = super().optgroups(name, value, attr)
        place = {str(pk): index for index, pk in enumerate(value)}
        for _group, options, _index in groups:
            options.sort(key=lambda each: place.get(str(each["value"]), 0))
        return groups


class BlockForm(forms.Form):
    """One block's fields: a setting under its name, a text under its own."""

    kind: ClassVar[str]

    def __init__(self, *args: Any, block: Block, language: str, **kwargs: Any):
        self.block = block
        self.language = language
        initial = {
            **block.settings,
            **{name: block.text(name, language) for name in block.type.texts},
        }
        super().__init__(
            *args, prefix=f"content-{block.id}", initial=initial, **kwargs
        )

    def settings(self) -> dict[str, Any]:
        """What was filled in; an empty field is a setting not chosen yet."""
        return {
            name: value
            for name in self.block.type.settings
            if (value := self.cleaned_data.get(name)) not in (None, "", [])
        }

    def texts(self) -> dict[str, dict[str, str]]:
        """The block's texts, those of the other languages as they were."""
        if not self.block.type.texts:
            return {}
        written = {
            name: self.cleaned_data.get(name) or ""
            for name in self.block.type.texts
        }
        return {
            **{code: dict(each) for code, each in self.block.texts.items()},
            self.language: written,
        }


def _text(label: Any, longest: int, help_text: Any = "") -> forms.CharField:
    return forms.CharField(
        label=label,
        max_length=longest,
        required=False,
        help_text=help_text,
        widget=UnfoldAdminTextInputWidget,
    )


def _link(help_text: Any = "") -> forms.CharField:
    return _text(
        _("Link"),
        500,
        help_text
        or _("A page of your store, such as /offers, or a whole address."),
    )


class HeadingForm(BlockForm):
    kind = "heading"
    text = _text(_("Text"), 200)


class TextForm(BlockForm):
    kind = "text"
    body = forms.CharField(
        label=_("Text"),
        required=False,
        widget=AdminTinyMCE(mce_attrs={"height": 300, "width": "100%"}),
    )


class PictureForm(BlockForm):
    kind = "picture"
    image = forms.CharField(
        required=False, max_length=500, widget=forms.HiddenInput
    )
    alt = _text(
        _("What it shows"),
        200,
        _(
            "Read aloud, and shown where a mail program blocks pictures. "
            "Include any words that are in the picture."
        ),
    )
    url = _link(_("Optional: where a click on the picture leads."))

    @property
    def source(self) -> str:
        """The picture's address, for the page to show it."""
        image = self["image"].value()
        if not image or "://" in image:
            return image or ""
        return TenantFileSystemStorage().url(image)


class ButtonForm(BlockForm):
    kind = "button"
    label = _text(_("Words on it"), 80)
    url = _link()


class ProductsForm(BlockForm):
    kind = "products"
    products = forms.ModelMultipleChoiceField(
        label=_("Products"),
        queryset=Product.objects.all(),
        required=False,
        help_text=_(
            "Up to 12, in the order you choose them. Their names and prices "
            "are those of the moment each email leaves."
        ),
        widget=ProductsInOrder(
            ProductImage._meta.get_field("product"), admin.site
        ),
    )
    per_row = forms.TypedChoiceField(
        label=_("Layout"),
        coerce=int,
        choices=[
            (1, _("A list, one under the other")),
            (2, _("Two in a row, with larger photos")),
        ],
        widget=UnfoldAdminSelectWidget,
    )

    def clean_products(self) -> list[int]:
        # In the order they were posted, which the query does not keep.
        found = {product.pk for product in self.cleaned_data["products"]}
        posted = self["products"].value() or []
        chosen = [int(pk) for pk in posted if int(pk) in found]
        if len(chosen) > MAX_PRODUCTS:
            raise ValidationError(
                gettext("Choose up to %(most)d products.")
                % {"most": MAX_PRODUCTS}
            )
        return chosen


class CouponForm(BlockForm):
    kind = "coupon"
    promotion = forms.TypedChoiceField(
        label=_("Offer"),
        coerce=int,
        empty_value=None,
        required=False,
        widget=UnfoldAdminSelect2Widget,
        help_text=_(
            "An offer with a code anyone may use. The email shows its name, "
            "its code and its last day."
        ),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        field = self.fields["promotion"]
        assert isinstance(field, forms.TypedChoiceField)
        field.choices = _offers(self.block.settings.get("promotion"))


def _offers(chosen: int | None) -> list[tuple[int | str, str]]:
    """The offers with a public code, those that start later too. The one
    *chosen* stays, or a save would drop it unseen."""
    offers = showable_offers().order_by("-pk")
    names: dict[int, str] = {
        offer.pk: offer.safe_translation_getter("name", any_language=True)
        or offer.slug
        for offer in offers
    }
    if chosen is not None and chosen not in names:
        names[chosen] = gettext("An offer that can no longer be used")
    return [("", "---------"), *names.items()]


class LineForm(BlockForm):
    kind = "line"


FORMS: dict[str, type[BlockForm]] = {
    form.kind: form
    for form in (
        HeadingForm,
        TextForm,
        PictureForm,
        ButtonForm,
        ProductsForm,
        CouponForm,
        LineForm,
    )
}


def _block(data: Mapping[str, Any]) -> Block:
    return Block(
        id=data["id"],
        type=TYPES[data["type"].partition("@")[0]],
        settings=data["settings"],
        texts=data["texts"],
    )


class BlocksEditor:
    """The blocks of *content*, or those a page posted over them."""

    def __init__(
        self, content: Mapping[str, Any], *, language: str, data: Any = None
    ) -> None:
        saved = {each["id"]: each for each in content["blocks"]}
        self.language = language
        self.content_before = content
        self.is_posted = data is not None and PRESENT in data
        blocks = self._posted(data, saved) if self.is_posted else saved.values()
        self.forms = [
            FORMS[block.type.name](
                data if self.is_posted else None,
                block=block,
                language=language,
            )
            for block in map(_block, blocks)
        ]

    @staticmethod
    def _posted(
        data: Any, saved: Mapping[str, dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """The posted blocks in their order, each over its saved self. One of
        a type there is not, or that comes twice, was never on the page."""
        blocks: dict[str, dict[str, Any]] = {}
        for posted in data.getlist(ORDER):
            match = _POSTED.fullmatch(posted)
            if match is None or match[2] not in TYPES or match[1] in blocks:
                continue
            block_id, name = match.groups()
            before = saved.get(block_id)
            if before is None or before["type"] != TYPES[name].key:
                before = {**new_block(name), "id": block_id}
            blocks[block_id] = before
        return list(blocks.values())

    def is_valid(self) -> bool:
        # Every form is asked, so that the page marks each fault at once.
        faulty = [form for form in self.forms if not form.is_valid()]
        return not faulty

    def content(self) -> dict[str, Any]:
        """The document as posted; raises ``ValidationError``."""
        if not self.is_posted:
            return clean_content(dict(self.content_before))
        return clean_content(
            {
                "blocks": [
                    {
                        "id": form.block.id,
                        "type": form.block.type.key,
                        "settings": form.settings(),
                        "texts": form.texts(),
                    }
                    for form in self.forms
                ]
            }
        )

    def new_forms(self) -> list[BlockForm]:
        """An empty form of each type, for the page to add."""
        return [
            FORMS[name](
                block=_block({**new_block(name), "id": NEW_ID}),
                language=self.language,
            )
            for name in TYPES
        ]


class EditorWidget(forms.Widget):
    """Draws the editor its form gave it."""

    editor: BlocksEditor
    preview_url: str = ""
    seen: str = ""

    class Media:
        js = ("admin/js/newsletter_blocks.js",)

    @property
    def media(self) -> forms.Media:
        # Those of every block that can be added.
        found = forms.Media(js=self.Media.js)
        for form in FORMS.values():
            for each in form.base_fields.values():
                found += each.widget.media
        return found

    def value_from_datadict(self, data: Any, files: Any, name: str) -> None:
        return None

    def render(
        self, name: str, value: Any, attrs: Any = None, renderer: Any = None
    ) -> SafeString:
        return render_to_string(
            "admin/newsletter/editor.html",
            {
                "editor": self.editor,
                "preview_url": self.preview_url,
                "order": ORDER,
                "present": PRESENT,
                "seen_name": SEEN,
                "seen": self.seen,
                "language": self.editor.language or get_language(),
            },
        )
