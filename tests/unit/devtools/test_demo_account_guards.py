"""The guards that keep the shared demo logins usable.

A demo store prints an account's password on its own login page, so the
credential mutations that would lock everybody out are refused, and
refused ONLY on these accounts: the same code path runs for every real
customer on every other store. Mail addressed to a demo mailbox is
dropped rather than sent.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import pytest
from allauth.mfa.models import Authenticator
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage
from django.test import TestCase
from extra_settings.models import Setting

from core import demo_account as core_demo
from core import mail as core_mail
from core.adapter import MFAAdapter
from core.demo_account import demo_account_emails, is_demo_account
from devtools.demo_account import content as account_content
from devtools.demo_store import content as store_content
from tenant.allauth_adapter import TenantAccountAdapter


class _Passed:
    status_code = 200


class _User:
    is_authenticated = True

    def __init__(self, email: str):
        self.email = email


@pytest.mark.django_db
class TestDemoAccountLookup(TestCase):
    """``demo_account_emails`` is the seam every guard reads."""

    def _arm(self, **overrides):

        values = {
            "DEMO_ACCOUNT_ENABLED": True,
            "DEMO_ACCOUNT_EMAIL": account_content.RETAIL_EMAIL,
            "DEMO_ACCOUNT_B2B_EMAIL": account_content.B2B_EMAIL,
            **overrides,
        }
        for name, value in values.items():
            Setting.objects.update_or_create(
                name=name,
                defaults={
                    "value_type": (
                        Setting.TYPE_BOOL
                        if isinstance(value, bool)
                        else Setting.TYPE_STRING
                    ),
                    "value": value,
                },
            )

    def test_empty_when_the_store_has_not_armed_it(self):

        self._arm(DEMO_ACCOUNT_ENABLED=False)
        assert demo_account_emails() == frozenset()

    def test_both_accounts_when_armed(self):

        self._arm()
        assert demo_account_emails() == frozenset(
            {account_content.RETAIL_EMAIL, account_content.B2B_EMAIL}
        )

    def test_matching_ignores_case_and_padding(self):

        self._arm()
        user = type(
            "U", (), {"email": f"  {account_content.RETAIL_EMAIL.upper()} "}
        )
        assert is_demo_account(user())

    def test_an_ordinary_customer_is_not_the_demo_account(self):

        self._arm()
        user = type("U", (), {"email": "someone@example.com"})
        assert not is_demo_account(user())


@pytest.mark.django_db
class TestAdapterGuards(TestCase):
    """The adapters are the only seam that works for the app flow.

    `/_allauth/app/v1/**` resolves its session token inside a VIEW
    DECORATOR, so `request.user` is still anonymous while middleware
    runs — a middleware guard never fired against staging and the
    request fell through to `set_password`, which 500'd. These hooks run
    where allauth has already resolved the user.
    """

    def _adapter(self, demo_emails):

        original = core_demo.demo_account_emails
        core_demo.demo_account_emails = lambda: frozenset(demo_emails)
        self.addCleanup(setattr, core_demo, "demo_account_emails", original)
        return TenantAccountAdapter()

    def test_refuses_a_password_change_on_the_demo_account(self):
        adapter = self._adapter({account_content.RETAIL_EMAIL})
        with pytest.raises(ValidationError):
            adapter.set_password(
                _User(account_content.RETAIL_EMAIL), "whatever"
            )

    def test_allows_a_password_change_for_everybody_else(self):

        adapter = self._adapter({account_content.RETAIL_EMAIL})
        user = get_user_model().objects.create_user(
            email="real@example.com", password="OriginalPass-1"
        )
        adapter.set_password(user, "ReplacementPass-2")
        user.refresh_from_db()
        assert user.check_password("ReplacementPass-2")

    def test_refuses_to_delete_the_published_address(self):
        """Login is by email, so deleting the address on the card is the
        one email operation that costs everybody their way in."""
        adapter = self._adapter({account_content.RETAIL_EMAIL})
        address = type(
            "E", (), {"email": account_content.RETAIL_EMAIL, "primary": True}
        )
        assert adapter.can_delete_email(address()) is False

    def test_refuses_a_new_password_during_validation(self):
        """``clean_password`` is the hook that produces a USABLE refusal:
        it runs inside form validation, so allauth renders a 400 with a
        message instead of the 500 a post-validation raise gives."""
        adapter = self._adapter({account_content.RETAIL_EMAIL})
        with pytest.raises(ValidationError):
            adapter.clean_password(
                "Whatever-2026", user=_User(account_content.RETAIL_EMAIL)
            )

    def test_allows_a_new_password_for_everybody_else(self):

        adapter = self._adapter({account_content.RETAIL_EMAIL})
        # A fixed username: a generated ``{Adjective}{Noun}`` one could
        # resemble the password, which the similarity validator refuses.
        user = get_user_model().objects.create_user(
            email="real@example.com",
            username="real-shopper",
            password="OriginalPass-1",
        )
        assert adapter.clean_password("ReplacementPass-2", user=user)

    def test_signup_is_unaffected(self):
        """Signup calls ``clean_password`` with no user at all."""
        adapter = self._adapter({account_content.RETAIL_EMAIL})
        assert adapter.clean_password("BrandNewPass-3", user=None)


@pytest.mark.django_db
class TestMfaCannotLockOutTheDemoAccount(TestCase):
    """Enrolment is left alone; the LOCKOUT is what is prevented.

    allauth 65.19 has no pre-enrolment adapter hook, and blocking it
    would mean reaching into internals. But the login stage asks
    ``is_mfa_enabled`` before demanding a code, so answering False means
    a factor a visitor enrolled cannot stop the next person signing in.
    """

    def _adapter(self, demo_emails):

        original = core_demo.demo_account_emails
        core_demo.demo_account_emails = lambda: frozenset(demo_emails)
        self.addCleanup(setattr, core_demo, "demo_account_emails", original)
        return MFAAdapter()

    def test_never_demanded_for_a_demo_login(self):
        adapter = self._adapter({account_content.RETAIL_EMAIL})
        assert (
            adapter.is_mfa_enabled(_User(account_content.RETAIL_EMAIL)) is False
        )

    def test_the_wholesale_login_too(self):
        adapter = self._adapter(
            {account_content.RETAIL_EMAIL, account_content.B2B_EMAIL}
        )
        assert adapter.is_mfa_enabled(_User(account_content.B2B_EMAIL)) is False

    def test_a_real_customer_keeps_their_second_factor(self):
        """The whole point: this must not weaken anybody else's account."""

        adapter = self._adapter({account_content.RETAIL_EMAIL})
        user = get_user_model().objects.create_user(
            email="real@example.com", password="OriginalPass-1"
        )
        # No authenticators, so False — but via the real implementation,
        # not the demo short-circuit. Enrolling one would flip it.
        assert adapter.is_mfa_enabled(user) is False

        Authenticator.objects.create(
            user=user, type=Authenticator.Type.TOTP, data={"secret": "x"}
        )
        assert adapter.is_mfa_enabled(user) is True


@pytest.mark.django_db
class TestMailSuppression(TestCase):
    """Mail addressed to a shared demo login is dropped before delivery.

    A stranger walking the checkout or asking for a password reset
    generates mail the operator never asked for, to an address that may
    not even forward — and a bounce counts against the platform's
    sending domain.
    """

    def _backend(self, demo_emails):

        # `demo_store_mailboxes`, not `demo_account_emails`: the set the
        # backend suppresses is the shared LOGINS plus the addresses the
        # demo store publishes for itself, which have no mailbox behind
        # them either.
        original = core_mail.demo_store_mailboxes
        core_mail.demo_store_mailboxes = lambda: frozenset(demo_emails)
        self.addCleanup(setattr, core_mail, "demo_store_mailboxes", original)
        return core_mail.DemoRecipientSuppressingBackend(
            alias="default", relay="relay"
        )

    @staticmethod
    def _message(to, cc=None):

        return EmailMessage(
            subject="s", body="b", to=list(to), cc=list(cc or [])
        )

    def test_drops_a_message_addressed_only_to_the_demo_account(self):

        backend = self._backend({account_content.RETAIL_EMAIL})
        mail.outbox = []
        sent = backend.send_messages(
            [self._message([account_content.RETAIL_EMAIL])]
        )
        assert sent == 0
        assert mail.outbox == []

    def test_keeps_a_message_to_a_real_customer(self):

        backend = self._backend({account_content.RETAIL_EMAIL})
        mail.outbox = []
        sent = backend.send_messages([self._message(["real@example.com"])])
        assert sent == 1
        assert len(mail.outbox) == 1

    def test_strips_the_demo_address_from_a_mixed_recipient_list(self):

        backend = self._backend({account_content.RETAIL_EMAIL})
        mail.outbox = []
        backend.send_messages(
            [self._message(["real@example.com", account_content.RETAIL_EMAIL])]
        )
        assert mail.outbox[0].to == ["real@example.com"]

    def test_strips_a_demo_address_hidden_in_cc(self):

        backend = self._backend({account_content.RETAIL_EMAIL})
        mail.outbox = []
        backend.send_messages(
            [
                self._message(
                    ["real@example.com"],
                    cc=[account_content.RETAIL_EMAIL],
                )
            ]
        )
        assert mail.outbox[0].cc == []

    def test_matches_a_display_name_form(self):

        backend = self._backend({account_content.RETAIL_EMAIL})
        mail.outbox = []
        sent = backend.send_messages(
            [self._message([f"Demo <{account_content.RETAIL_EMAIL}>"])]
        )
        assert sent == 0

    def test_is_a_passthrough_on_a_store_with_no_demo_account(self):

        backend = self._backend(set())
        mail.outbox = []
        sent = backend.send_messages(
            [self._message([account_content.RETAIL_EMAIL])]
        )
        assert sent == 1
        assert len(mail.outbox) == 1


class TestDemoStoreMailboxes(TestCase):
    """The store's own published address is a suppressed address too.

    A demo store publishes a mailbox on its OWN domain — the footer and
    the contact page of a public showcase must not carry the operator's
    inbox, which is what they carried until 2026-09-19. Nothing is
    listening behind it, so a contact-form notification sent there is
    the bounce `core.mail` exists to prevent.
    """

    def test_publishes_on_the_stores_own_domain(self):
        """The address follows the tenant, never a hardcoded host.

        The showcase is `demo.grooveshop.space` in production and
        `demo-staging.grooveshop.space` on staging; one literal would
        make one of them publish the other's address.
        """

        with mock.patch(
            "devtools.demo_store.content.tenant_document_context",
            return_value=("demo-staging.grooveshop.space", "GrooveShop Demo"),
        ):
            self.assertEqual(
                store_content._demo_contact_email(),
                "hello@demo-staging.grooveshop.space",
            )

    def test_falls_back_to_the_platform_host_not_a_personal_mailbox(self):

        with (
            mock.patch(
                "devtools.demo_store.content.tenant_document_context",
                return_value=("", "GrooveShop Demo"),
            ),
            self.settings(
                APP_MAIN_HOST_NAME="grooveshop.space",
                INFO_EMAIL="someone@personal.example",
            ),
        ):
            resolved = store_content._demo_contact_email()

        self.assertEqual(resolved, "hello@grooveshop.space")
        self.assertNotIn("personal.example", resolved)

    def test_the_published_address_joins_the_suppressed_set(self):
        with (
            mock.patch.object(
                core_demo,
                "demo_account_emails",
                return_value=frozenset({account_content.RETAIL_EMAIL}),
            ),
            mock.patch(
                "extra_settings.models.Setting.get",
                side_effect=lambda name, default=None: {
                    "CONTACT_EMAIL": "hello@demo.grooveshop.space",
                    "INVOICE_SELLER_EMAIL": "hello@demo.grooveshop.space",
                }.get(name, default),
            ),
        ):
            mailboxes = core_demo.demo_store_mailboxes()

        self.assertIn(account_content.RETAIL_EMAIL, mailboxes)
        self.assertIn("hello@demo.grooveshop.space", mailboxes)

    def test_another_letter_is_another_mailbox(self):
        """``str.lower`` turns a Kelvin sign into ``k``; the guards compare
        mailboxes as every other check does."""
        login = "kiosk@demo.grooveshop.space"
        other = f"{chr(0x212A)}iosk@demo.grooveshop.space"
        with mock.patch.object(
            core_demo,
            "demo_account_emails",
            return_value=frozenset({login}),
        ):
            self.assertFalse(
                core_demo.is_demo_account(SimpleNamespace(email=other))
            )
        self.assertEqual(
            core_mail.without_demo_mailboxes(
                [other, "Kiosk@Demo.GrooveShop.space"], frozenset({login})
            ),
            [other],
        )

    def test_is_empty_on_a_store_with_no_demo_account(self):
        # The gate is the same one that publishes the credentials, so an
        # ordinary merchant's mail is never inspected.
        with mock.patch.object(
            core_demo, "demo_account_emails", return_value=frozenset()
        ):
            self.assertEqual(core_demo.demo_store_mailboxes(), frozenset())

    def test_the_published_address_is_not_treated_as_a_login(self):
        """`is_demo_account` must keep meaning "a shared login".

        Widening it would refuse a password change to any customer whose
        address happened to match the store's published one.
        """
        with mock.patch.object(
            core_demo,
            "demo_account_emails",
            return_value=frozenset({account_content.RETAIL_EMAIL}),
        ):
            shopper = SimpleNamespace(email="hello@demo.grooveshop.space")
            self.assertFalse(core_demo.is_demo_account(shopper))
