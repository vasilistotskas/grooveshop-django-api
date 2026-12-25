"""The catalogue a store's documents are validated against (staff route)."""

from __future__ import annotations

from drf_spectacular.utils import extend_schema
from rest_framework.request import Request
from rest_framework.response import Response

from builder.rendering import CatalogueRenderer
from builder.schema import NOT_FOUND, STORE_UNAVAILABLE, TAGS
from builder.serializers import BuilderCatalogueSerializer
from builder.services.review import offered_catalogue
from builder.views.base import StaffView


class CatalogueView(StaffView):
    """What an AI app writes blocks with: the storefront's catalogue for
    this store and the limits a document is held to."""

    renderer_classes = [CatalogueRenderer]

    @extend_schema(
        tags=TAGS,
        responses={
            200: BuilderCatalogueSerializer,
            **NOT_FOUND,
            **STORE_UNAVAILABLE,
        },
        description=(
            "`{catalogue, limits, languages}`. `catalogue` is the storefront's own "
            "catalogue for this store, the one every save is validated "
            "against, as the storefront serves it (its keys are not "
            "camelCased): `hash`, `blocks` (each block and section type "
            "with its `schema`, `version`, `kinds`, `presets`, "
            "`translatable`, `children`, `limits`), `documentKinds`, "
            "`templates`, `icons`. With `$defs`, a `$ref` in a `schema` "
            "stands for the shape of that name; with `childGroups`, "
            "`@<name>` in `children.allowed` stands for the types of that "
            "group. A block whose store feature is off is "
            "left out, since a save would refuse it, though a group may "
            "still name it. `limits`: the caps "
            "every document is held to (`BUILDER_MAX_SECTIONS_PER_DOCUMENT`, "
            "`BUILDER_MAX_BLOCKS_PER_NODE`, `BUILDER_MAX_DEPTH`, "
            "`BUILDER_MAX_DOCUMENT_BYTES`); a block's own `limits` can only "
            "tighten them. `languages`: `base`, the language a draft's "
            "settings are written in, `overlays`, those its `i18n` may "
            "hold (the platform's, whatever the store's own default "
            "language), and `served`, those the store serves "
            "(`available_locales`, or its default alone): a text is "
            "written in `base` and in each overlay language listed there. "
            "503 `storefront_unavailable` when the storefront "
            "cannot answer."
        ),
    )
    def get(self, request: Request) -> Response:
        return Response(offered_catalogue())
