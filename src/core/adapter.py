from allauth.mfa.adapter import DefaultMFAAdapter
from django.conf import settings

from core.db.encrypted_fields import decrypt_value, encrypt_value
from core.demo_account import is_demo_account
from tenant.credentials import tenant_site_name, tenant_totp_issuer
from tenant.membership import bound_tenant

#: How every Fernet token begins (its version byte and the high bytes of its
#: time, in base64); neither a base32 secret nor a hexadecimal seed can.
FERNET_TOKEN_PREFIX = "gAAAAA"


def _webauthn_rp_id() -> str:
    """Return the WebAuthn ``rpId`` for the currently-resolved tenant.

    Passkeys are anchored to the registering origin's eTLD+1 — a
    passkey registered on ``store-a.com`` will not assert on
    ``store-b.com``. Returning ``settings.APP_MAIN_HOST_NAME`` for every
    tenant would silently break passkey enrolment on every tenant
    except the platform domain.

    Resolution order:
      1. ``connection.tenant.primary_domain`` — the public hostname the
         operator entered when creating the tenant.
      2. Domain row matching ``connection.tenant`` via the
         django-tenants DomainMixin (first non-empty value).
      3. ``settings.APP_MAIN_HOST_NAME`` — platform fallback.
      4. ``'localhost'`` — final fallback for unit tests.
    """
    tenant = bound_tenant()
    if tenant is not None:
        try:
            domain = tenant.domains.filter(is_primary=True).first()
        except Exception:
            domain = None
        if domain and getattr(domain, "domain", ""):
            return domain.domain
    return getattr(settings, "APP_MAIN_HOST_NAME", "localhost")


class MFAAdapter(DefaultMFAAdapter):
    """Tenant-scoped MFA identity.

    Both the passkey relying-party name and the TOTP issuer are the
    STORE the user enrolled on. allauth's defaults read the Site
    framework's current site for both, which on a multi-tenant
    deployment is whichever ``Site`` row ``SITE_ID`` points at — one
    store's name shown to every other store's users.
    """

    def is_mfa_enabled(self, user, types=None) -> bool:
        """A shared demo login never has a second factor DEMANDED.

        This is what allauth's login stage asks before it requires a
        code (``mfa/stages.py``), so answering False here means that
        even if a visitor enrols TOTP or a passkey on the shared
        account, the NEXT person can still sign in with the published
        password. Enrolment itself is left alone — allauth 65.19 has no
        pre-enrolment adapter hook, and blocking it would mean reaching
        into internals — but the lockout it would otherwise cause is
        what actually matters, and that is gone.

        The nightly reset deletes any authenticator a visitor left
        behind, so the row does not accumulate either.

        False for nobody else: ``demo_account_emails()`` is empty unless
        the store publishes a demo login.
        """
        if is_demo_account(user):
            return False
        return super().is_mfa_enabled(user, types=types)

    def get_public_key_credential_rp_entity(self):
        return {
            "id": _webauthn_rp_id(),
            "name": tenant_site_name(),
        }

    def get_totp_issuer(self) -> str:
        return tenant_totp_issuer()

    def encrypt(self, text: str) -> str:
        """The secret of an authenticator app and the seed of the recovery
        codes, as they are stored (``docs/secret-encryption.md``)."""
        return encrypt_value(text)

    def decrypt(self, encrypted_text: str) -> str:
        # The release before this one stored them as they are, and its last
        # pods still do while this one rolls out. The next release encrypts
        # what is left, and this condition goes with it.
        if not encrypted_text.startswith(FERNET_TOKEN_PREFIX):
            return encrypted_text
        return decrypt_value(encrypted_text)
