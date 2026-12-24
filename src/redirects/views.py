"""The public read of a store's redirects, which the storefront keeps and
consults where it would answer 404."""

from __future__ import annotations

from django.conf import settings
from django.core import cache as django_cache
from drf_spectacular.utils import extend_schema
from rest_framework.decorators import (
    api_view,
    permission_classes,
    renderer_classes,
)
from rest_framework.permissions import AllowAny
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from redirects.models import Redirect
from redirects.paths import encode_target
from tenant.membership import bound_tenant


def redirect_map_cache_key(generation: int) -> str:
    return f"redirects:map:{generation}"


def _collect() -> dict[str, dict[str, str | bool]]:
    rows = Redirect.objects.filter(is_active=True).values_list(
        "from_path", "to_path", "permanent"
    )
    return {
        source: {"to": encode_target(target), "permanent": permanent}
        for source, target, permanent in rows
    }


# The keys are paths, so the body must not go through the camelCase
# renderer, which would rewrite them.
@extend_schema(  # ty: ignore[invalid-argument-type]
    responses={
        200: {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "properties": {
                    "to": {"type": "string"},
                    "permanent": {"type": "boolean"},
                },
                "required": ["to", "permanent"],
            },
            "description": (
                "The store's active redirects as {old path: {to, "
                "permanent}}. An old path is percent-decoded, Unicode NFC, "
                "lower case, without a trailing slash or query; one without "
                "a language prefix also answers under each prefix, and in a "
                "language the store serves the target gets the same prefix. "
                "``to`` is an ASCII path of the store, ready for a Location "
                "header; permanent is a 301, otherwise 302."
            ),
        }
    },
    tags=["Redirects"],
)
@api_view(["GET"])
@permission_classes([AllowAny])
@renderer_classes([JSONRenderer])
def public_redirects(request):
    tenant = bound_tenant()
    if tenant is None:
        return Response(_collect())
    key = redirect_map_cache_key(tenant.cache_generation)
    data = django_cache.cache.get(key)
    if data is None:
        data = _collect()
        django_cache.cache.set(key, data, settings.REDIRECTS_MAP_CACHE_SECONDS)
    return Response(data)
