"""A list read's paging, the same for every area: ``limit`` and ``offset``
in, ``{count, results}`` out.
"""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.db.models import QuerySet
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

#: The furthest page a list read accepts.
OFFSET_MAX = 100_000


class PageInputSerializer(serializers.Serializer):
    limit = serializers.IntegerField(
        min_value=1,
        max_value=settings.STAFF_AGENT_LIST_LIMIT,
        default=settings.STAFF_AGENT_LIST_LIMIT,
        help_text=_("How many rows to return."),
    )
    offset = serializers.IntegerField(
        min_value=0,
        max_value=OFFSET_MAX,
        default=0,
        help_text=_("How many rows to skip, to read the next page."),
    )


def page(rows: QuerySet, data: dict[str, Any]) -> dict[str, Any]:
    """The page of *rows* the input asks for. *rows* is ordered by the
    caller, by something unique, so no row is on two pages."""
    start = data["offset"]
    return {
        "count": rows.count(),
        "results": list(rows[start : start + data["limit"]]),
    }


def paged(row: type[serializers.Serializer]) -> type[serializers.Serializer]:
    """The output of a list read whose rows are *row*."""
    return type(
        f"{row.__name__}Page",
        (serializers.Serializer,),
        {
            "count": serializers.IntegerField(help_text="Rows, in all."),
            "results": row(many=True),
        },
    )
