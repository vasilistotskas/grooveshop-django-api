"""Encrypt the authenticator secrets that are stored already.

``core.adapter.MFAAdapter`` writes the secret of an authenticator app and the
seed of its recovery codes encrypted; this converts the rows from before it.
``mfa_authenticator`` is allauth's table, in ``public`` for the staff and in
every store's schema for its customers. ``user`` is in both lists of apps too,
so its migration runs in each of them, on that schema's own rows.

The release before keeps serving meanwhile, and reads both forms. Each row is
read under its lock and written in a transaction of its own
(``core.authenticator_secrets.rewrite``), hence ``atomic = False``: a sign-in
waits for one short write, never for the whole table, and no two rows are held
at once, so none can deadlock with a sign-in that holds both of its own. A
recovery code spent just before stays spent; one spent just after finds the
encrypted seed.

It can run again: a row that is encrypted is left alone. That is also how a run
that met a lock it could not get in time goes on. What the pods of the release
before write after it has passed is converted by ``manage.py
rotate_tenant_secrets`` (``docs/secret-encryption.md``).

Backwards it changes nothing: the release before reads the encrypted form.
"""

from django.db import migrations

from core.authenticator_secrets import encrypted, rewrite, rows_with_secrets


def encrypt_authenticator_secrets(apps, schema_editor):
    model = apps.get_model("mfa", "Authenticator")
    # A list: every row is written, and committed, while the loop goes on.
    for pk in list(
        rows_with_secrets(model).order_by("pk").values_list("pk", flat=True)
    ):
        rewrite(model, pk, encrypted)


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
