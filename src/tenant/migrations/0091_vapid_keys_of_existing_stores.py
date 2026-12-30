from django.db import migrations
from django_tenants.utils import get_public_schema_name

from tenant.validators import generate_vapid_keys


def provision(apps, schema_editor):
    """Give each existing store its own pair. Never replace a pair."""
    Tenant = apps.get_model("tenant", "Tenant")
    stores = Tenant.objects.exclude(schema_name=get_public_schema_name())
    for store in stores.filter(vapid_private_key="", vapid_public_key=""):
        store.vapid_private_key, store.vapid_public_key = generate_vapid_keys()
        store.save(update_fields=["vapid_private_key", "vapid_public_key"])


class Migration(migrations.Migration):
    dependencies = [
        ("tenant", "0090_vapid_keys"),
    ]

    operations = [
        migrations.RunPython(provision, migrations.RunPython.noop),
    ]
