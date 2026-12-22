"""ViewContent and AddToCart, the two events a shopper's browsing raises
(django #1076, ``docs/meta-capi-browse-events.md``)."""

from __future__ import annotations

import time

from django import db
from django.db import transaction
from django.http import HttpRequest
from django_tenants import utils as tenant_utils

from core.utils.i18n import resolve_request_language
from meta_capi.events import StandardEvent
from meta_capi.request_context import visitor_context
from meta_capi.services import is_capi_enabled
from meta_capi.tasks import dispatch_browse_event
from tenant import celery as tenant_celery
from tenant.internal import is_storefront_caller


def report_browse_event(
    request: HttpRequest,
    event_name: StandardEvent,
    *,
    product_id: int,
    quantity: int,
) -> None:
    """Queue ``event_name`` for Meta, if this request may be reported.

    It must come from the storefront's server, state ad consent, carry the
    browser's event id, and belong to a store that can send. Without any
    one of them nothing is queued and the request itself is unaffected.
    """
    if not is_storefront_caller(request):
        return
    visitor = visitor_context(request)
    if visitor is None or visitor.event_id is None:
        return
    if not is_capi_enabled():
        return
    schema_name = db.connection.schema_name
    kwargs = {
        "event_name": str(event_name),
        "product_id": product_id,
        "quantity": quantity,
        "language": resolve_request_language(request),
        "event_id": visitor.event_id,
        # When the visitor did it, not when the task runs.
        "event_time": int(time.time()),
        "fbp": visitor.fbp,
        "fbc": visitor.fbc,
        "client_ip_address": visitor.client_ip_address,
        "client_user_agent": visitor.client_user_agent,
    }

    def publish() -> None:
        # ``publish_or_drop``, not ``dispatch_on_commit``: an event lost to a
        # broker outage is an ad signal, while a kept one would write the
        # visitor's address and click ids into ``DeferredDispatch``.
        with tenant_utils.schema_context(schema_name):
            tenant_celery.publish_or_drop(dispatch_browse_event, **kwargs)

    transaction.on_commit(publish)
