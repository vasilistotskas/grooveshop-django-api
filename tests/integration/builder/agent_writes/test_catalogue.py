"""The block catalogue an AI app reads, the one its writes are held to."""

from __future__ import annotations

import pytest
from django.urls import reverse
from rest_framework import status

from core.utils.i18n import available_language_codes
from tenant.membership import bound_tenant
from tests.integration.builder.agent_writes.support import READ_ONLY, bearer
from tests.integration.builder.conftest import api_as
from tests.utils.openapi import assert_matches_response

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("catalogue", "features_on", "staff_ai_access"),
]


class TestTheCatalogue:
    def test_an_app_reads_what_its_writes_are_held_to(
        self, staff, app, catalogue, openapi_schema, settings
    ):
        settings.BUILDER_MAX_DEPTH = 4

        response = bearer(app, staff, READ_ONLY).get(
            reverse("builder:catalogue")
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["catalogue"]["hash"] == catalogue.hash
        # The storefront's keys travel untouched, as it served them.
        assert body["catalogue"]["blocks"] == catalogue.blocks
        assert body["catalogue"]["documentKinds"] == catalogue.document_kinds
        assert body["limits"] == {
            "maxSectionsPerDocument": settings.BUILDER_MAX_SECTIONS_PER_DOCUMENT,
            "maxBlocksPerNode": settings.BUILDER_MAX_BLOCKS_PER_NODE,
            "maxDepth": 4,
            "maxDocumentBytes": settings.BUILDER_MAX_DOCUMENT_BYTES,
        }
        tenant = bound_tenant()
        assert tenant is not None
        assert body["languages"] == {
            "base": settings.PARLER_DEFAULT_LANGUAGE_CODE,
            "overlays": sorted(
                available_language_codes()
                - {settings.PARLER_DEFAULT_LANGUAGE_CODE}
            ),
            "served": sorted(tenant.served_locales),
        }
        assert_matches_response(
            openapi_schema, "/api/v1/builder/catalogue", body
        )

    @pytest.mark.parametrize(
        ("available", "served"),
        [([], ["el"]), (["en", "el"], ["el", "en"])],
        ids=["the default alone", "every language it lists"],
    )
    def test_the_languages_a_text_needs_are_the_ones_the_store_serves(
        self, admin, catalogue, monkeypatch, available, served
    ):
        # A store that lists no languages serves its default alone: an
        # app writing its page owes no other language, though the platform
        # has more (`overlays`).
        store = bound_tenant()
        monkeypatch.setattr(store, "default_locale", "el")
        monkeypatch.setattr(store, "available_locales", available)

        languages = (
            api_as(admin).get(reverse("builder:catalogue")).json()["languages"]
        )

        assert languages["served"] == served

    def test_a_block_whose_feature_is_off_is_left_out(
        self, admin, catalogue, features_on
    ):
        features_on.side_effect = lambda name: name != "newsletter"

        blocks = (
            api_as(admin)
            .get(reverse("builder:catalogue"))
            .json()["catalogue"]["blocks"]
        )

        types = [block["type"] for block in blocks]
        assert "newsletter" not in types
        assert len(types) == len(catalogue.blocks) - 1

    def test_a_block_naming_a_feature_unknown_here_is_left_out(
        self, admin, catalogue, features_on
    ):
        def features(name: str) -> bool:
            if name == "newsletter":
                raise KeyError(name)
            return True

        features_on.side_effect = features

        blocks = (
            api_as(admin)
            .get(reverse("builder:catalogue"))
            .json()["catalogue"]["blocks"]
        )

        assert blocks == [
            block for block in catalogue.blocks if block["type"] != "newsletter"
        ]

    def test_the_short_form_reaches_an_app_as_the_storefront_wrote_it(
        self, admin, catalogue, features_on
    ):
        """Its names are the storefront's (never camel-cased), its blocks name
        their shapes, and a group still lists a type this store lacks."""
        features_on.side_effect = lambda name: name != "newsletter"
        shape = {"type": "string", "enum": ["extra_small", "none"]}
        catalogue.short_form = {
            "$defs": {"s_1a_2b": shape},
            "childGroups": {"small_things": ["newsletter", "slide"]},
        }
        hero = next(b for b in catalogue.blocks if b["type"] == "hero")
        hero["schema"]["properties"]["gap_size"] = {"$ref": "#/$defs/s_1a_2b"}
        hero["children"]["allowed"] = ["@small_things"]

        body = api_as(admin).get(reverse("builder:catalogue")).json()

        offered = body["catalogue"]
        assert offered["$defs"] == {"s_1a_2b": shape}
        assert offered["childGroups"] == {
            "small_things": ["newsletter", "slide"]
        }
        assert offered["blocks"] == [
            block for block in catalogue.blocks if block["type"] != "newsletter"
        ]
        assert hero in offered["blocks"]

    def test_no_storefront_is_a_503(self, admin, catalogue):
        catalogue.status = 500

        response = api_as(admin).get(reverse("builder:catalogue"))

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["code"] == "storefront_unavailable"
