"""Give the AI apps already connected for staff every area scope of the
AI app's writes (epic django#985): blog, catalogue, reviews, orders and
promotions, declared together so connected staff connect again once.

As ``0081_staff_clients_builder_scope``: a staff client holds the scopes
it registered with, so it would get ``invalid_scope`` asking for one
added later. Every client holding an ``admin:*`` scope gets the whole
staff list as it stands in this release. It only adds a scope a client
may ask for: what a token holds is still what the person grants on the
consent page, within their role. The reverse is a no-op: the release
before this one ignores a scope it does not know.
"""

from django.db import migrations

STAFF_SCOPE_PREFIX = "admin:"

# ``agent.staff.STAFF_CLIENT_SCOPES`` in this release.
STAFF_CLIENT_SCOPES = (
    "admin:orders:read",
    "admin:sales:read",
    "admin:profit:read",
    "admin:catalog:read",
    "admin:customers:read",
    "admin:reviews:read",
    "admin:messages:read",
    "admin:builder:read",
    "admin:builder:write",
    "admin:blog:read",
    "admin:blog:write",
    "admin:catalog:write",
    "admin:reviews:write",
    "admin:orders:write",
    "admin:promotions:read",
    "admin:promotions:write",
    "offline_access",
)


def widen_staff_clients(apps, schema_editor):
    client_model = apps.get_model("allauth_idp_oidc", "Client")
    for client in client_model.objects.filter(
        scopes__contains=STAFF_SCOPE_PREFIX
    ).only("pk", "scopes"):
        held = [line.strip() for line in client.scopes.split("\n")]
        if any(scope.startswith(STAFF_SCOPE_PREFIX) for scope in held):
            client_model.objects.filter(pk=client.pk).update(
                scopes="\n".join(STAFF_CLIENT_SCOPES)
            )


class Migration(migrations.Migration):
    dependencies = [
        ("tenant", "0084_drop_agent_stripe_delegated_column"),
        ("allauth_idp_oidc", "0003_client_allow_uri_wildcards"),
    ]

    operations = [
        migrations.RunPython(widen_staff_clients, migrations.RunPython.noop),
    ]
