"""Store the authenticator secrets of every row encrypted.

``mfa_authenticator`` is allauth's table, in ``public`` for the staff and in
every store's schema for its customers. ``user`` is in both lists of apps too,
so its migration runs in each of them, on that schema's own rows.

Everything it does is written here, and nothing of it is shared with the code
that reads these rows today (``core.authenticator_secrets``): what a migration
does never changes, that code may.

Each row is read under its lock, the one allauth takes to spend a recovery
code, and written in a transaction of its own, hence ``atomic = False``: a
sign-in waits for one short write, never for the whole table, and no two rows
are held at once, so none can deadlock with a sign-in that holds both of its
own. Only the secrets change, never which codes are spent.

It can run again: a value that is encrypted is left alone, whatever its key.
That is also how a run that met a lock it could not get in time goes on.
Backwards it changes nothing.
"""

from django.db import migrations, transaction

from core.db.encrypted_fields import encrypt_value

#: How every Fernet token begins (its version byte and the high bytes of its
#: time, in base64); neither a base32 secret nor a hexadecimal seed can.
FERNET_TOKEN_PREFIX = "gAAAAA"


def _encrypted(value):
    return (
        value if value.startswith(FERNET_TOKEN_PREFIX) else encrypt_value(value)
    )


def encrypt_authenticator_secrets(apps, schema_editor):
    rows = apps.get_model("mfa", "Authenticator").objects.filter(
        type__in=("totp", "recovery_codes")
    )
    # A list: every row is written, and committed, while the loop goes on.
    for pk in list(rows.order_by("pk").values_list("pk", flat=True)):
        with transaction.atomic():
            row = rows.select_for_update().filter(pk=pk).first()
            if row is None:
                continue
            data = dict(row.data)
            for name in ("secret", "seed"):
                if name in data:
                    data[name] = _encrypted(data[name])
            if data.get("migrated_codes") is not None:
                data["migrated_codes"] = [
                    _encrypted(code) for code in data["migrated_codes"]
                ]
            if data != row.data:
                row.data = data
                row.save(update_fields=["data"])


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("user", "0047_security_stamp"),
        ("mfa", "0003_authenticator_type_uniq"),
    ]

    operations = [
        migrations.RunPython(
            encrypt_authenticator_secrets, migrations.RunPython.noop
        ),
    ]
