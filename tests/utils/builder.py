"""A stand-in for the storefront's block catalogue, at the HTTP boundary.

``builder.storefront`` is the only module that talks to the storefront,
and it does so with ``requests``; patching ``requests.get`` there leaves
every line of Django's own code real. The blocks below are small but cover
each rule the validator has: a section with children and a limit, a block
with children of its own, a group-only block, a theme block, a feature
gate, a per-document limit, rich text, references and translatable
settings.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any
from unittest import mock

import requests
from django.db import connection

from builder.models import BuilderDocument
from builder.storefront import clear_catalogue_cache

HASH = "catalogue-hash-1"


def _schema(**properties: Any) -> dict[str, Any]:
    required = [
        name for name, spec in properties.items() if spec.pop("required", False)
    ]
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


TEXT = {"type": "string", "maxLength": 100}

#: The storefront's link union: an external address, a fixed route, or a
#: reference whose kind is in the data.
LINK = {
    "oneOf": [
        {
            "type": "object",
            "properties": {"href": {"type": "string", "maxLength": 1000}},
            "required": ["href"],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {"route": {"enum": ["/", "/products", "/offers"]}},
            "required": ["route"],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {
                "ref": {
                    "type": "object",
                    "properties": {
                        "kind": {
                            "enum": [
                                "product",
                                "category",
                                "blogCategory",
                                "blogPost",
                                "page",
                                "contentPage",
                            ]
                        },
                        "id": {"type": ["integer", "string"]},
                    },
                    "required": ["kind", "id"],
                    "additionalProperties": False,
                }
            },
            "required": ["ref"],
            "additionalProperties": False,
        },
    ]
}


def default_blocks() -> list[dict[str, Any]]:
    return [
        {
            "type": "hero",
            "version": 2,
            "accepts": [1],
            "schema": _schema(
                title={**TEXT, "required": True},
                body={"type": "string", "contentMediaType": "text/html"},
                productId={"type": "integer"},
                categoryId={"type": "integer"},
                pageSlug={"type": "string"},
                contentSlug={"type": "string"},
                mediaId={"type": "integer"},
                blogCategoryId={"type": "integer"},
                topicId={"type": "integer"},
                link=LINK,
                cards={
                    "type": "array",
                    "items": _schema(link=LINK),
                    "maxItems": 5,
                },
                bullets={
                    "type": "array",
                    "items": {"type": "string", "maxLength": 20},
                    "maxItems": 3,
                },
            ),
            "translatable": ["/title", "/body", "/bullets"],
            "refs": {
                "/productId": "product",
                "/categoryId": "category",
                "/pageSlug": "page",
                "/contentSlug": "contentPage",
                "/mediaId": "media",
                "/blogCategoryId": "blogCategory",
                "/topicId": "topic",
            },
            "linkRefs": ["/link", "/cards/*/link"],
            "limits": {"maxBlocks": 3},
            "children": {"allowed": ["slide"], "maxDepth": 1},
            "kinds": ["section"],
            "templates": ["home"],
        },
        {
            "type": "slide",
            "version": 1,
            "accepts": [],
            "schema": _schema(caption=TEXT),
            "translatable": ["/caption"],
            "refs": {},
            "linkRefs": [],
            "limits": {},
            "children": {"allowed": []},
            "kinds": ["block"],
        },
        {
            "type": "columns",
            "version": 1,
            "accepts": [],
            "schema": _schema(),
            "translatable": [],
            "refs": {},
            "linkRefs": [],
            "limits": {"maxPerTemplate": 2},
            "children": {"allowed": ["column"]},
            "kinds": ["section"],
        },
        {
            "type": "column",
            "version": 1,
            "accepts": [],
            "schema": _schema(),
            "translatable": [],
            "refs": {},
            "linkRefs": [],
            "limits": {},
            "children": {"allowed": ["item"]},
            "kinds": ["block"],
        },
        {
            "type": "item",
            "version": 1,
            "accepts": [],
            "schema": _schema(label=TEXT),
            "translatable": ["/label"],
            "refs": {},
            "linkRefs": [],
            "limits": {},
            "children": {"allowed": ["item"]},
            "kinds": ["block"],
        },
        {
            "type": "announcement",
            "version": 1,
            "accepts": [],
            "schema": _schema(
                text={**TEXT, "required": True}, pageSlug={"type": "string"}
            ),
            "translatable": ["/text"],
            "refs": {"/pageSlug": "page"},
            "linkRefs": [],
            "limits": {},
            "children": {"allowed": []},
            "kinds": ["section"],
            "groups": ["header"],
        },
        {
            "type": "footer_note",
            "version": 1,
            "accepts": [],
            "schema": _schema(text=TEXT),
            "translatable": ["/text"],
            "refs": {},
            "linkRefs": [],
            "limits": {},
            "children": {"allowed": []},
            "kinds": ["section"],
            "groups": ["footer", "main_menu"],
        },
        {
            "type": "theme",
            "version": 1,
            "accepts": [],
            "schema": _schema(radius={"enum": ["none", "md", "lg"]}),
            "translatable": [],
            "refs": {},
            "linkRefs": [],
            "limits": {},
            "children": {"allowed": []},
            "kinds": ["section"],
            "groups": ["theme"],
        },
        {
            "type": "newsletter",
            "version": 1,
            "accepts": [],
            "schema": _schema(heading=TEXT),
            "translatable": ["/heading"],
            "refs": {},
            "linkRefs": [],
            "limits": {},
            "children": {"allowed": []},
            "kinds": ["section"],
            "feature": "newsletter",
        },
        {
            "type": "banner",
            "version": 1,
            "accepts": [],
            "schema": _schema(text=TEXT),
            "translatable": ["/text"],
            "refs": {},
            "linkRefs": [],
            "limits": {},
            "children": {"allowed": []},
            "kinds": ["section"],
        },
    ]


def default_document_kinds() -> dict[str, Any]:
    """A page and a template carry SEO fields at the document's root."""
    seo = {
        "schema": _schema(
            seoTitle={"type": "string", "maxLength": 70},
            seoDescription={"type": "string", "maxLength": 300},
            seoKeywords={"type": "string", "maxLength": 255},
        ),
        "translatable": ["/seoTitle", "/seoDescription", "/seoKeywords"],
        "linkRefs": [],
    }
    return {"page": seo, "template": seo}


def default_icons() -> list[dict[str, Any]]:
    """The catalogue's ``icons``, as the storefront states them: each name
    with the editor's label in every language."""
    return [
        {
            "name": "i-fa6-solid-robot",
            "labels": {"el": "Ρομπότ", "en": "Robot"},
        },
        {
            "name": "i-lucide-zap",
            "labels": {"el": "Κεραυνός", "en": "Lightning"},
        },
    ]


#: What a catalogue states about a page's address (``reservedSegments``,
#: ``pageSlugPattern``, ``templatesWithoutAddress``) and which sections each
#: page takes (``templateAccepts``), for a payload a test builds by hand.
PAGE_SLUG_PATTERN = "^[a-z0-9-]+$"
PAGE_ADDRESS: dict[str, Any] = {
    "reservedSegments": [],
    "pageSlugPattern": PAGE_SLUG_PATTERN,
    "templatesWithoutAddress": [],
    "templateAccepts": {},
}


def anchor_block(type_name: str, page: str) -> dict[str, Any]:
    """A block that is the anchor of *page*, as the storefront states one."""
    return {
        "type": type_name,
        "version": 1,
        "accepts": [1],
        "schema": _schema(),
        "translatable": [],
        "refs": {},
        "linkRefs": [],
        "limits": {"maxPerTemplate": 1},
        "children": {"allowed": []},
        "kinds": ["section"],
        "templates": [page],
        "anchorOf": [page],
    }


def anchor_default(type_name: str) -> dict[str, Any]:
    """The document of a page that a store saved none of: its anchor alone."""
    return document((type_name, section(f"{type_name}@1")))


def group_anchor_block(type_name: str, group: str) -> dict[str, Any]:
    """A block that is the working part of section group *group*."""
    raw = anchor_block(type_name, group)
    del raw["templates"], raw["anchorOf"], raw["limits"]["maxPerTemplate"]
    return {**raw, "groups": [group]}


def group_anchor_keys(type_name: str, group: str) -> dict[str, Any]:
    """What the catalogue says of a group with a working part."""
    return {
        "groupAnchors": {group: type_name},
        "groupDefaults": {group: anchor_default(type_name)},
        "groupAccepts": {group: ["columns"]},
    }


class FakeCatalogue:
    """``requests.get`` for ``/api/builder/catalogue``."""

    def __init__(self, blocks: list[dict[str, Any]] | None = None) -> None:
        self.blocks = default_blocks() if blocks is None else blocks
        self.document_kinds = default_document_kinds()
        self.icons = default_icons()
        #: ``iconSets``; a storefront from before it has no key.
        self.icon_sets: dict[str, list[str]] | None = None
        self.reserved_segments = ["about", "api", "cart", "el", "en", "home"]
        self.templates = ["home", "about", "contact", "product"]
        self.templates_without_address: list[str] | None = []
        self.hash = HASH
        self.calls: list[dict[str, Any]] = []
        self.failure: Exception | None = None
        #: The catalogue root ``dataLimits``, when blocks declare data.
        self.data_limits: dict[str, int] | None = None
        self.status = 200
        #: ``templateDefaults``; a storefront from before anchors has no key.
        self.template_defaults: dict[str, Any] | None = None
        #: ``templatesAnchorFirst``; a storefront from before it has no key.
        self.templates_anchor_first: list[str] | None = []
        #: ``groupAnchors``, ``groupDefaults`` and ``groupAccepts``; a
        #: storefront whose groups have no working part has none of them.
        self.groups: dict[str, Any] = {}
        #: ``$defs`` and ``childGroups``; the long form has neither key.
        self.short_form: dict[str, Any] = {}

    def gain_anchor(self, type_name: str, page: str) -> None:
        """The storefront's release that gives *page* its anchor."""
        self.blocks.append(anchor_block(type_name, page))
        self.template_defaults = {
            **(self.template_defaults or {}),
            page: anchor_default(type_name),
        }
        self.hash = f"{self.hash}-{type_name}"
        clear_catalogue_cache()

    def gain_group_anchor(self) -> None:
        """The storefront's release that gives the footer its working part."""
        self.blocks.append(group_anchor_block("store_footer", "footer"))
        self.groups = group_anchor_keys("store_footer", "footer")
        self.hash = f"{self.hash}-store_footer"
        clear_catalogue_cache()

    def get(self, url: str, **kwargs: Any) -> mock.Mock:
        self.calls.append({"url": url, **kwargs})
        if self.failure is not None:
            raise self.failure
        response = mock.Mock(spec=requests.Response)
        etag = f'"{self.hash}"'
        if kwargs.get("headers", {}).get("If-None-Match") == etag:
            response.status_code = 304
            response.headers = {"ETag": etag}
            return response
        response.status_code = self.status
        response.headers = {"ETag": etag}
        body: dict[str, Any] = {
            "hash": self.hash,
            "blocks": self.blocks,
            "documentKinds": self.document_kinds,
            "templates": self.templates,
            "reservedSegments": self.reserved_segments,
            "pageSlugPattern": PAGE_SLUG_PATTERN,
            "icons": self.icons,
            "templateAccepts": {},
            **self.groups,
            **self.short_form,
        }
        # ``None`` is a storefront from before the key.
        if self.templates_without_address is not None:
            body["templatesWithoutAddress"] = self.templates_without_address
        if self.icon_sets is not None:
            body["iconSets"] = self.icon_sets
        if self.data_limits is not None:
            body["dataLimits"] = self.data_limits
        if self.template_defaults is not None:
            body["templateDefaults"] = self.template_defaults
        if self.templates_anchor_first is not None:
            body["templatesAnchorFirst"] = self.templates_anchor_first
        response.json.return_value = body
        return response


def section(
    type_: str, settings: dict[str, Any] | None = None, **extra: Any
) -> dict[str, Any]:
    return {"type": type_, "settings": settings or {}, **extra}


def document(*sections: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    """``document(("a", section(...)), ...)`` in the given order."""
    return {
        "sections": dict(sections),
        "order": [section_id for section_id, _ in sections],
    }


def hero(title: str = "Welcome", **settings: Any) -> dict[str, Any]:
    return section("hero@2", {"title": title, **settings})


def reviewed_now(*keys: str) -> dict[str, int]:
    """The ``reviewed`` revisions a person who looked at the current drafts
    of *keys* sends with a publish, schedule or share (the editor's
    ``draftRevision`` of each). A key with no document is left out, so the
    call still meets the refusal it is testing."""
    return dict(
        BuilderDocument.objects.filter(key__in=keys).values_list(
            "key", "draft_revision"
        )
    )


@contextmanager
def catalogue_reads_at_release_locks(
    catalogue: FakeCatalogue,
) -> Generator[list[int]]:
    """How often the storefront had been asked for the catalogue each time the
    store's release lock (``publishing.lock_release_sequence``) was taken."""
    seen: list[int] = []

    def watch(execute, sql, params, many, context):
        if "pg_advisory_xact_lock" in sql:
            seen.append(len(catalogue.calls))
        return execute(sql, params, many, context)

    with connection.execute_wrapper(watch):
        yield seen
