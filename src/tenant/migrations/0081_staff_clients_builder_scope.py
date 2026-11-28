"""Give the AI apps already connected for staff the page builder scopes.

A staff client (an OAuth client registered on the platform's issuer) holds
the staff scopes it registered with, frozen when it registered
(``agent.oidc.AgentOIDCAdapter._register_staff_client``), so it would get
``invalid_scope`` asking for ``admin:builder:read`` or
``admin:builder:write``, added with it. Every
client holding an ``admin:*`` scope gets the whole staff list as it stands
in this release. Clients live in the public schema, which is the only one
this app migrates. It only adds a scope a client may ask for: what a token
holds is still what the person grants on the consent page, within their
role. The reverse is a no-op: the release before this one ignores a scope
it does not know.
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
        ("tenant", "0080_drop_chat_api_key_column"),
        ("allauth_idp_oidc", "0003_client_allow_uri_wildcards"),
    ]

    operations = [
        migrations.RunPython(widen_staff_clients, migrations.RunPython.noop),
    ]
