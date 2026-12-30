import re
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction
from django.db.models.functions import Coalesce

from notification.models.push import PushSubscription, endpoint_digest
from user.models import UserAccount


def service_host(endpoint: str) -> str | None:
    if not endpoint.isascii() or re.search(r"[\x00-\x20\x7f\\#]", endpoint):
        return None
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        return None
    host = parts.netloc.lower()
    if parts.scheme != "https" or not re.fullmatch(
        r"[a-z0-9-]+(?:\.[a-z0-9-]+)*", host
    ):
        return None
    for allowed in settings.PUSH_SERVICE_HOSTS:
        if (
            host.endswith(allowed)
            if allowed.startswith(".")
            else host == allowed
        ):
            return host
    return None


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
def subscribe(account, *, endpoint, keys, language, family):
    # Serialise the device budget even for an account with no devices yet.
    # ``no_key``: rows that only reference the account are not held up.
    UserAccount.objects.select_for_update(no_key=True).only("pk").get(
        pk=account.pk
    )
    digest = endpoint_digest(endpoint)
    devices = PushSubscription.objects
    values = dict(
        account=account,
        endpoint=endpoint,
        language=language,
        family=family,
        **keys,
    )
    device, created = devices.select_for_update().get_or_create(
        digest=digest, defaults=values
    )
    if not created:
        if device.account_id == account.pk:
            for field, value in values.items():
                setattr(device, field, value)
            device.save()
            return
        # A new id cancels jobs for the former owner, even on a later move back.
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
        others.filter(pk__in=victims).delete()
