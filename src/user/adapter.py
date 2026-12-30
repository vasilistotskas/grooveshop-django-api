from __future__ import annotations

import logging
from typing import NoReturn

from allauth.account.adapter import DefaultAccountAdapter
from allauth.account.internal.userkit import filter_users_by_email
from allauth.core.internal.httpkit import clean_client_ip
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from allauth.usersessions.adapter import DefaultUserSessionsAdapter
from django.conf import settings
from django.contrib.sessions.models import Session
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpRequest, HttpResponseRedirect
from django.utils.http import url_has_allowed_host_and_scheme
lazy from allauth.socialaccount.internal.flows.login import (
    _login as login_with_provider,
)
lazy from allauth.socialaccount.models import SocialAccount
lazy from allauth.usersessions.models import UserSession

from core.client_ip import client_ip_or_peer
from core.utils.i18n import get_user_language, resolve_request_language
from core.utils.tenant_urls import get_tenant_frontend_url
from tenant.celery import dispatch_on_commit
from tenant.membership import bound_tenant
from tenant.middleware import tenant_domain_set
from user.code_attempts import PROVE_ADDRESS, REAUTHENTICATE, CodeAttempts
from user.emails import ALLAUTH_TYPES, REAUTHENTICATION_CODE, AllauthMail
from user.models.account import UserAccount
from user.services import logins, mailbox_proof
from user.signup_form import record_marketing_refusal
lazy from user import kept_signup, tasks

logger = logging.getLogger(__name__)


#: What the code of a mail is for, by the mail's type; the last one stands in
#: for a code and is refused with it.
_CODE_PURPOSES = {
    REAUTHENTICATION_CODE: REAUTHENTICATE,
    ALLAUTH_TYPES["account/email/email_confirmation_signup"]: PROVE_ADDRESS,
    ALLAUTH_TYPES["account/email/email_confirmation"]: PROVE_ADDRESS,
    ALLAUTH_TYPES["account/email/account_already_exists"]: PROVE_ADDRESS,
}


class UserSessionsAdapter(DefaultUserSessionsAdapter):
    @transaction.atomic
    def end_sessions(self, sessions) -> None:
        """End *sessions*, with what they were given. The account's row first,
        as a change of its address or password takes it: of two endings at
        once, one waits before it holds anything of the other's. Then the
        tokens and the sessions, in the order a sign-out takes them.

        A session that is getting a new key meanwhile (``session_key_changed``)
        is waited for at its row, and ended under the key it has then. Its push
        devices go once the rows are held, under either key."""
        list(
            UserAccount.objects.select_for_update(no_key=True)
            .filter(pk__in={session.user_id for session in sessions})
            .order_by("pk")
            .values_list("pk")
        )
        keys = [session.session_key for session in sessions]
        logins.clear_up(keys)
        list(
            Session.objects.select_for_update()
            .filter(session_key__in=keys)
            .order_by("session_key")
            .values_list("session_key")
        )
        sessions = list(
            UserSession.objects.filter(
                pk__in=[session.pk for session in sessions]
            )
        )
        new_keys = {session.session_key for session in sessions} - set(keys)
        logins.clear_up(new_keys)
        logins.forget_session_devices(new_keys.union(keys))
        super().end_sessions(sessions)


class UserAccountAdapter(DefaultAccountAdapter):
    def save_user(self, request, user, form, commit=True):
        user = super().save_user(request, user, form, commit=False)
        assert isinstance(user, UserAccount)
        user.language_code = resolve_request_language(request)
        if commit:
            user.save()
        return user

    def send_mail(self, template_prefix, email, context):
        """Send allauth's mail as the email type its prefix names.

        allauth builds the mail's context and calls this with the
        template prefix (``account/email/login_code``); the prefix picks
        the type (``user.emails.ALLAUTH_TYPES``, a prefix it does not
        know raises ``KeyError``) and the pipeline renders, brands and
        sends it like every other mail. A code asked for to reauthenticate
        comes under the sign-in code's prefix, told apart by its context:
        it is a type of its own, so it does not call itself a sign-in code.

        The language is the recipient's when allauth names one, and
        otherwise the visitor's who asked for the email (an unknown
        address, an address that already has an account, a notice).
        ``self.request`` is that visitor's request: ``BaseAdapter``
        reads it from ``allauth.core.context.request``, which
        ``AccountMiddleware`` sets for the whole request.

        The mail is sent from a task, not here. allauth's own
        ``send_mail`` talks SMTP inside the view, so on 2026-09-15 a
        transient smtp.gmail.com 421 ("Server busy") surfaced as a 500
        from ``/_allauth/app/v1/auth/signup`` and a real person could not
        create an account. In a task a 421 is a retry. The context is
        reduced to text for the queue (``AllauthMail``), and the task is
        queued after the commit: the confirmation must not go out for a
        signup whose transaction then rolls back, and the schema has to
        be pinned at registration rather than read from a connection
        that has since snapped back to public.

        A code that could not be used is not mailed: past the day's attempts
        (``user.code_attempts``) the request answers 429 here.
        """
        type_key = (
            REAUTHENTICATION_CODE
            if context.get("reauthentication")
            else ALLAUTH_TYPES[template_prefix]
        )
        if purpose := _CODE_PURPOSES.get(type_key):
            CodeAttempts(purpose, email).refuse_if_used_up(self.request)
        user = context.get("user")
        language = (
            get_user_language(user)
            if user is not None
            else resolve_request_language(self.request)
        )
        mail = AllauthMail.from_allauth(
            address=email, language=language, context=context
        )
        dispatch_on_commit(
            tasks.send_allauth_email_task, kwargs=mail.task_kwargs(type_key)
        )

    def send_password_reset_mail(self, user, email, context):
        """Send a reset link only to an address that may open the account.

        allauth finds the account by any of its addresses, an unverified
        one too, and a reset link to an address someone only added to an
        account that has a verified one would hand that account to the
        address's mailbox (``mailbox_proof.opens_account``). The visitor
        sees the same answer either way.
        """
        if not mailbox_proof.opens_account(user, email):
            logger.info(
                "Password reset not sent: address unverified on account",
                extra={"user_id": user.pk},
            )
            return
        super().send_password_reset_mail(user, email, context)

    def get_client_ip(self, request: HttpRequest) -> str:
        """
        Resolve the client IP for UserSession tracking and rate limiting.

        ``core.client_ip.client_ip_or_peer``: the edge-proven visitor, else
        the peer Traefik saw, else REMOTE_ADDR — so direct-to-Django callers
        (health probes, Celery-triggered HTTP, integration tests) still
        don't trip allauth's strict "header-or-nothing" default introduced
        in 65.14.2. A bare X-Real-IP is not believed: on the SSR path the
        Nuxt proxy fills it from the caller's own CF-Connecting-IP, which
        allauth's login-failure limits would then key on.
        """
        ip = client_ip_or_peer(request)
        cleaned = clean_client_ip(ip) if ip else None
        if not cleaned:
            raise PermissionDenied("Unable to determine client IP address")
        return cleaned


class SocialAccountAdapter(DefaultSocialAccountAdapter):
    # Email-based auto-connect is handled by allauth via:
    #   SOCIALACCOUNT_EMAIL_AUTHENTICATION = True
    #   SOCIALACCOUNT_EMAIL_AUTHENTICATION_AUTO_CONNECT = True

    # ``pre_social_login`` is intentionally NOT overridden.
    #
    # Earlier versions issued an ``ImmediateHttpResponse(HttpResponseRedirect)``
    # to a frontend URL when the matched local account had TOTP/WebAuthn
    # enrolled.  That short-circuited allauth's stage pipeline, which means
    # the headless contract was never produced and the Nuxt callback page
    # had no actionable state to resume.
    #
    # The headless ``AuthenticateStage`` (``allauth.mfa.stages``) already
    # intercepts *every* completed login — password and social — and emits a
    # 401 ``{"flows": [{"id": "mfa_authenticate", "is_pending": true}]}``
    # envelope that the Nuxt ``useAuth`` composable + ``handleAllAuthError``
    # know how to route to the TOTP challenge screen.  Verified against the
    # storefront's ``app/utils/error.ts`` flow handler and
    # ``shared/constants/index.ts`` ``MFA_AUTHENTICATE`` mapping.
    #
    # Removing the override therefore restores the canonical headless
    # behaviour without weakening MFA enforcement.

    def is_auto_signup_allowed(self, request, sociallogin):
        """allauth asks as it begins a sign-up with what the provider gave.
        One whose address needs a code is kept here (``user.kept_signup``) and
        goes no further."""
        allowed = super().is_auto_signup_allowed(request, sociallogin)
        email = kept_signup.address_to_prove(sociallogin) if allowed else None
        if email is None:
            return allowed
        self._keep(request, sociallogin, email)

    def _keep(self, request, sociallogin, email: str) -> NoReturn:
        self._end(
            sociallogin,
            kept_signup.begin(request, email=email, sociallogin=sociallogin),
        )

    def _end(self, sociallogin, response) -> NoReturn:
        if sociallogin.is_headless:
            # Back to the storefront, which asks where the sign-in stands.
            response = HttpResponseRedirect(sociallogin.state["next"])
        raise kept_signup.SignupEnded(response)

    def save_user(self, request, sociallogin, form=None):
        """Save a provider's new account and hand it the guest data of the
        addresses the provider verified, in one transaction once the
        provider has answered (its pages run in none, ``urls._atomic``).
        No proof follows such an address, so the claim commits with the
        account or neither does. So does the refusal of marketing email the
        request carries; a sign-up finished by *form* records it there
        (``user.signup_form``).

        A sign-up entered with its code at the same moment may have made an
        account with the address since allauth looked: the provider then signs
        in to it, as it would a moment later."""
        with transaction.atomic():
            email = sociallogin.user.email.lower()
            kept_signup.hold(email)
            taken = form is None and kept_signup.has_account(email)
            if not taken:
                return self._save_new(request, sociallogin, form)
        sociallogin.lookup()
        if not sociallogin.is_existing:
            self._keep(request, sociallogin, email)
        self._end(sociallogin, login_with_provider(request, sociallogin))

    def _save_new(self, request, sociallogin, form) -> UserAccount:
        user = super().save_user(request, sociallogin, form=form)
        if (
            not user.language_code
            or user.language_code == settings.LANGUAGE_CODE
        ):
            user.language_code = resolve_request_language(request)
            user.save(update_fields=["language_code"])
        mailbox_proof.claim_on_signup(user)
        # After the claim, which takes the guest orders: a guest's repeated
        # checkout holds one of them when it refuses.
        if form is None:
            record_marketing_refusal(request, user)
        return user

    def authenticate_by_email(self, sociallogin):
        """Sign in by a provider's verified address only into an account
        that address may open (``mailbox_proof.opens_account``).

        allauth's own takes the first account any verified address of the
        provider finds, matching every account's addresses, unverified ones
        too. An address only added to an account that has a verified one
        must not open it, so each verified address of the provider is tried
        in turn, as allauth's loop does, and the first account it may open
        signs in. None: the sign-in goes on as a new account's, like any
        address no account has proven.
        """
        for address in sociallogin.email_addresses:
            if not address.verified or not self.can_authenticate_by_email(
                sociallogin, address.email
            ):
                continue
            user = mailbox_proof.first_it_opens(
                filter_users_by_email(
                    address.email, prefer_verified=True, for_login=True
                ),
                address.email,
            )
            if user is not None:
                return user, address.email
        return None

    def get_connect_redirect_url(self, request, socialaccount: SocialAccount):
        """Honour ``next`` only when it stays on the ACTIVE store's own
        hostnames (its ``TenantDomain`` rows); the platform host is the
        allowed set only outside a store's schema. A static platform
        allowlist would both reject every other store's legitimate
        ``next`` and accept a redirect onto the first store's domain.
        """
        url = request.POST.get("next") or request.GET.get("next")
        allowed_hosts = tenant_domain_set(bound_tenant()) or {
            settings.APP_MAIN_HOST_NAME
        }
        if url and url_has_allowed_host_and_scheme(
            url, allowed_hosts=allowed_hosts
        ):
            return url
        return get_tenant_frontend_url(
            "/account", language=resolve_request_language(request)
        )
