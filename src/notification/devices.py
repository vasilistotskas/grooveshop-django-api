import re
from urllib.parse import urlsplit

from allauth.usersessions.models import UserSession
from django import db
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import DomainNameValidator
from django.db import transaction
from django.db.models.functions import Coalesce

from core.api.tokens import session_signs_in
from core.db.locks import held_across_calls
from notification.models.push import PushSubscription, endpoint_digest
from user.services.purchase_selection import lock_account

#: A DNS name in ASCII, no label over 63 characters. A longer one fails only
#: at the connection, with the address in the error.
_host_name = DomainNameValidator(accept_idna=False)


def push_service_name(host: str) -> str | None:
    """The ``PUSH_SERVICE_HOSTS`` entry that admits *host*. A log names this:
    below a leading dot the host itself is the customer's choice."""
    for allowed in settings.PUSH_SERVICE_HOSTS:
        if (
            host.endswith(allowed)
            if allowed.startswith(".")
            else host == allowed
        ):
            return allowed
    return None


def service_host(endpoint: str) -> str | None:
    if not endpoint.isascii() or re.search(r"[\x00-\x20\x7f\\#]", endpoint):
        return None
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        return None
    host = parts.netloc.lower()
    if parts.scheme != "https":
        return None
    try:
        _host_name(host)
    except ValidationError:
        return None
    return host if push_service_name(host) else None


def browser_family(agent: str) -> str:
    for family, tokens in (
        ("Edge", ("Edg/", "EdgiOS/", "EdgA/")),
        ("Firefox", ("Firefox/", "FxiOS/")),
        ("Samsung Internet", ("SamsungBrowser/",)),
        ("Opera", ("OPR/",)),
        ("Chrome", ("Chrome/", "CriOS/")),
        ("Safari", ("Safari/",)),
    ):
        if any(token in agent for token in tokens):
            return family
    return "Other"


@transaction.atomic
def subscribe(
    account,
    login: int | None,
    *,
    endpoint,
    keys,
    language,
    family,
) -> bool:
    """Give the device to *login*, the one the request came by, named by the id
    of allauth's row of its session (``core.api.tokens.login_of``): that stays
    when the session gets a new key or another token while the request runs.
    False, with nothing written, when it no longer signs *account* in."""
    # The account's lock also serialises the device budget, for an account
    # with no devices yet too. Under it the account is read again: a password
    # change or a deactivation can have run since the request was let in.
    current = lock_account(account.pk)
    session_key = (
        UserSession.objects.filter(pk=login)
        .values_list("session_key", flat=True)
        .first()
    )
    if (
        current is None
        or session_key is None
        or not session_signs_in([session_key], current)
    ):
        return False
    digest = endpoint_digest(endpoint)
    devices = PushSubscription.objects
    values = dict(
        account=account,
        session_key=session_key,
        endpoint=endpoint,
        language=language,
        family=family,
        **keys,
    )
    # One account at a time takes an endpoint over, until the commit. Without
    # this a third one finds the row it waited for gone and its own insert
    # refused. Advisory locks are per database, so the key names the schema.
    with held_across_calls(f"push_device:{db.connection.schema_name}:{digest}"):
        device, created = devices.select_for_update().get_or_create(
            digest=digest, defaults=values
        )
        if not created:
            if device.account_id == account.pk:
                for field, value in values.items():
                    setattr(device, field, value)
                device.save()
                return True
            # A new id cancels jobs for the former owner, even on a later
            # move back.
            device.delete()
            device = devices.create(digest=digest, **values)
    others = devices.filter(account=account).exclude(pk=device.pk)
    # A device nothing was sent to yet counts from when it subscribed, or
    # it would give way to one that stopped answering months ago.
    victims = list(
        others.order_by(
            Coalesce("last_delivered", "subscribed").desc(), "-pk"
        ).values_list("pk", flat=True)[settings.PUSH_DEVICES_PER_ACCOUNT - 1 :]
    )
    if victims:
        # A row another transaction holds is left, never waited for: it is
        # moving to another account, being delivered to or being removed.
        # Waiting deadlocks two accounts that take over each other's oldest
        # device; a device left over goes at the next registration.
        free = others.filter(pk__in=victims).select_for_update(skip_locked=True)
        others.filter(pk__in=list(free.values_list("pk", flat=True))).delete()
    return True
