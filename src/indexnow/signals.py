"""Queue the product and post pages whose content or address changed.

A product or a blog post is on the storefront while it is published
(``active`` and not deleted; a post is ``is_live``: published, its date not
in the future). A save of a published page queues its path, so does the save
that unpublishes it, so does the removal of the row, and a save of one of its
translations. A save that gives a published page another slug queues both
addresses. Everything else (a draft edited, a product no one can see, a
post dated in the future) queues nothing: the page does not exist for a
search engine, and its address must not leave the store early. Nor does
anything while the store's catalogue or blog is off: every such page answers
404.

A post dated in the future is queued when its date passes, by
``core.publication``'s sweep (``went_live``): nothing is saved then.

A redirect's old address is queued when the redirect is saved or removed.

A save writes the queue row in its own transaction, so a change that rolls
back is never announced. ``queryset.update()`` emits no signal and is
therefore not announced either; a bulk soft delete or restore goes row by
row (``core.mixins.soft_delete``) and is announced like a single one.

Category pages are in ``indexnow.categories``, the page builder's in
``indexnow.releases``.
"""

from __future__ import annotations

from typing import Any

from django.db.models.signals import post_delete, post_save, pre_save

from blog.models.post import BlogPost, BlogPostTranslation
from core.publication import went_live
from indexnow.service import is_announced, is_enabled, queue, queue_changed
from product.models.product import Product
from product.models.translation import ProductTranslation
from redirects.models import Redirect
from redirects.signals import redirects_changed

#: A save that touches only these is bookkeeping, not a change of the page.
_BOOKKEEPING_FIELDS = frozenset({"view_count", "updated_at"})

#: The store feature that serves each kind of page.
_FEATURES: dict[type[Product | BlogPost], str] = {
    Product: "catalogue",
    BlogPost: "blog",
}

_OLD_PATH = "_indexnow_old_path"


def _is_published(page: Product | BlogPost) -> bool:
    """Whether the storefront serves *page* now."""
    if isinstance(page, BlogPost):
        return page.is_live
    return page.active and not page.is_deleted


def _is_public(page: Product | BlogPost) -> bool:
    return is_announced(_FEATURES[type(page)]) and _is_published(page)


def _remember_address(
    sender: type[Product | BlogPost],
    instance: Any,
    update_fields=None,
    **kwargs,
) -> None:
    """Before a save: the address the page is published at, if it is."""
    setattr(instance, _OLD_PATH, None)
    if (
        instance._state.adding
        or (update_fields and set(update_fields) <= _BOOKKEEPING_FIELDS)
        or not is_announced(_FEATURES[sender])
    ):
        return
    stored = sender._base_manager.filter(pk=instance.pk).first()
    if stored is not None and _is_published(stored):
        setattr(instance, _OLD_PATH, stored.storefront_path)


def _queue_saved(
    sender: type, instance: Any, update_fields=None, **kwargs
) -> None:
    if update_fields and set(update_fields) <= _BOOKKEEPING_FIELDS:
        return
    paths = [getattr(instance, _OLD_PATH, None)]
    if _is_public(instance):
        paths.append(instance.storefront_path)
    queue_changed(*(path for path in paths if path is not None))


def _queue_deleted(sender: type, instance: Any, **kwargs) -> None:
    if _is_public(instance):
        queue_changed(instance.storefront_path)


def _queue_saved_translation(sender: type, instance: Any, **kwargs) -> None:
    if _is_public(instance.master):
        queue_changed(instance.master.storefront_path)


def _queue_went_live(sender: type, instance: Any, **kwargs) -> None:
    """A page dated in the future whose date just passed.

    Unlike a save, a failed queue write fails the sweep: the sweep then
    repeats its window, where a swallowed error would move past the page
    and leave it unannounced (``core.publication``)."""
    if sender in _FEATURES and _is_public(instance):
        queue([instance.storefront_path])


def _queue_redirect(sender: type, instance: Any, **kwargs) -> None:
    """A redirect saved or removed changes what its old address answers, and
    a search engine is told of redirected addresses too."""
    if is_enabled():
        queue_changed(instance.from_path)


def _queue_redirects(sender: type, paths: list[str], **kwargs) -> None:
    """A write of many redirects, which sends no ``post_save``."""
    if is_enabled():
        queue_changed(*paths)


redirects_changed.connect(
    _queue_redirects, dispatch_uid="indexnow.redirects_changed"
)
post_save.connect(
    _queue_redirect, sender=Redirect, dispatch_uid="indexnow.redirect_saved"
)
post_delete.connect(
    _queue_redirect, sender=Redirect, dispatch_uid="indexnow.redirect_deleted"
)

went_live.connect(_queue_went_live, dispatch_uid="indexnow.went_live")

for _page in _FEATURES:
    _name = _page.__name__.lower()
    pre_save.connect(
        _remember_address,
        sender=_page,
        dispatch_uid=f"indexnow.{_name}_pre_save",
    )
    post_save.connect(
        _queue_saved, sender=_page, dispatch_uid=f"indexnow.{_name}_saved"
    )
    post_delete.connect(
        _queue_deleted, sender=_page, dispatch_uid=f"indexnow.{_name}_deleted"
    )

for _translation in (ProductTranslation, BlogPostTranslation):
    post_save.connect(
        _queue_saved_translation,
        sender=_translation,
        dispatch_uid=f"indexnow.{_translation.__name__.lower()}_saved",
    )
