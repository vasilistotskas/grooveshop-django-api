from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import datetime
from functools import partial
from pathlib import PurePosixPath
from typing import Any, ClassVar

from django import db
from django.conf import settings
from django.contrib.auth.models import (
    AbstractBaseUser,
    PermissionsMixin,
)
from django.contrib.postgres.indexes import BTreeIndex, GinIndex
from django.db import models, router, transaction
from django.db.models.functions import Now
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from django_stubs_ext.db.models.manager import RelatedManager
from django_tenants.utils import get_public_schema_name
from phonenumber_field.modelfields import PhoneNumberField
lazy from allauth.account.models import EmailAddress

from core.fields.image import ImageAndSvgField, ImageSizeModelMixin
from core.fields.url import WebURLField
from core.models import TimeStampMixinModel, UUIDModel
from core.store_settings import store_setting
from core.utils.email import fold_mailbox, normalise_address
from core.utils.image_paths import image_to_media_path
from tenant.membership import is_platform_identity
from user.managers.account import UserAccountManager
from user.models.address_owner import AddressOwnerModel
from user.models.subscription import UserSubscription
from user.validators import ExtendedUnicodeUsernameValidator
lazy from user.models.address import UserAddress
lazy from user.services import photo_removal
lazy from user.services.subscription import ask_again_at_new_address

#: Where a store keeps the photos uploaded for its accounts. A file here
#: belongs to the account that shows it and to nothing else, so it is removed
#: with it (``user.services.photo_removal``).
USER_PHOTO_FOLDER = "uploads/users"

#: The photo and its size, which a save writes only when it changes the photo.
_PHOTO_FIELDS = frozenset({"image", "image_width", "image_height"})


def user_photo_upload_to(instance: UserAccount, filename: str) -> str:
    """A random name: one freed by a removal is never taken by another
    person's photo, which caches holding the old URL would confuse, and no
    name of a person is written into a URL."""
    suffix = PurePosixPath(filename).suffix.lower()
    return f"{USER_PHOTO_FOLDER}/{uuid.uuid4().hex}{suffix}"


class UserAccount(
    AddressOwnerModel,
    ImageSizeModelMixin,
    AbstractBaseUser,
    PermissionsMixin,
    UUIDModel,
    TimeStampMixinModel,
):
    username_validator = ExtendedUnicodeUsernameValidator()

    id = models.BigAutoField(primary_key=True)
    username = models.CharField(
        _("Username"),
        max_length=settings.ACCOUNT_USERNAME_MAX_LENGTH,
        unique=True,
        blank=True,
        null=True,
        # `format_lazy`, not an f-string and not `%`. An f-string is
        # resolved before `_()` sees it, so the msgid carried the actual
        # number and never matched the catalogue. `lazy % dict` is no
        # better here: it returns a plain str, which would resolve the
        # translation at import time and freeze one language into a model
        # field. `format_lazy` stays lazy until the text is read.
        # The missing space after "fewer." went with the f-string — the
        # two literals concatenated to "fewer.Letters".
        # The help text said "Required." on a ``blank=True, null=True``
        # field, and it cost the site owner an afternoon: trying to add
        # a blog author, he read "Required", typed the person's actual
        # name ("Κωνσταντίνος Βάσκος") into what is a machine handle,
        # and the validator rejected the space. The label was the bug —
        # nothing here ever needed filling in, and the display name
        # lives in ``first_name``/``last_name`` (which is what
        # ``full_name`` and every byline read).
        help_text=format_lazy(
            _(
                "Optional login handle — NOT the person's name, which "
                "belongs in First/Last name. Leave blank and one is "
                "generated from the email. {max} characters or fewer; "
                "letters, digits and @/./+/-/_ only (no spaces)."
            ),
            max=settings.ACCOUNT_USERNAME_MAX_LENGTH,
        ),
        validators=[username_validator],
        error_messages={
            "unique": _("A user with that username already exists."),
        },
    )
    email = models.EmailField(_("Email Address"), max_length=254, unique=True)
    first_name = models.CharField(
        _("First Name"), max_length=255, blank=True, default=""
    )
    last_name = models.CharField(
        _("Last Name"), max_length=255, blank=True, default=""
    )
    phone = PhoneNumberField(
        _("Phone Number"), null=True, blank=True, default=""
    )
    city = models.CharField(_("City"), max_length=255, blank=True, default="")
    zipcode = models.CharField(
        _("Zip Code"), max_length=255, blank=True, default=""
    )
    address = models.CharField(
        _("Address"), max_length=255, blank=True, default=""
    )
    place = models.CharField(_("Place"), max_length=255, blank=True, default="")
    country = models.ForeignKey(
        "country.Country",
        related_name="residents",
        null=True,
        blank=True,
        default=None,
        on_delete=models.SET_NULL,
        verbose_name=_("Country"),
    )
    region = models.ForeignKey(
        "region.Region",
        related_name="residents",
        null=True,
        blank=True,
        default=None,
        on_delete=models.SET_NULL,
        verbose_name=_("Region"),
    )
    image = ImageAndSvgField(
        _("Image"),
        upload_to=user_photo_upload_to,
        blank=True,
        null=True,
        width_field="image_width",
        height_field="image_height",
    )
    # The size a browser shows the image at (EXIF orientation applied),
    # measured by ``ImageAndSvgField``; null for an SVG.
    image_width = models.PositiveIntegerField(
        _("Width"), null=True, blank=True, editable=False
    )
    image_height = models.PositiveIntegerField(
        _("Height"), null=True, blank=True, editable=False
    )
    is_active = models.BooleanField(_("Active"), default=True)
    is_staff = models.BooleanField(_("Staff"), default=False)
    birth_date = models.DateField(_("Birth Date"), blank=True, null=True)
    twitter = WebURLField(
        _("Twitter Profile"), blank=True, null=True, default=""
    )
    linkedin = WebURLField(
        _("LinkedIn Profile"), blank=True, null=True, default=""
    )
    facebook = WebURLField(
        _("Facebook Profile"), blank=True, null=True, default=""
    )
    instagram = WebURLField(
        _("Instagram Profile"), blank=True, null=True, default=""
    )
    website = WebURLField(_("Website"), blank=True, null=True, default="")
    youtube = WebURLField(
        _("Youtube Profile"), blank=True, null=True, default=""
    )
    github = WebURLField(_("Github Profile"), blank=True, null=True, default="")
    bio = models.TextField(_("Bio"), blank=True, default="")
    total_xp = models.PositiveBigIntegerField(_("Total XP"), default=0)
    reengagement_email_count = models.PositiveSmallIntegerField(
        _("Re-engagement Email Count"),
        default=0,
        help_text=_("Number of re-engagement emails sent to this user."),
    )
    last_reengagement_email_at = models.DateTimeField(
        _("Last Re-engagement Email At"),
        null=True,
        blank=True,
        help_text=_("Timestamp of the most recent re-engagement email."),
    )
    # Nullable, not a boolean with a default: the column is additive (an
    # old pod's INSERT does not name it) and the timestamp is the proof of
    # WHEN the customer asked to stop (GDPR art. 7(1) accountability).
    marketing_opted_out_at = models.DateTimeField(
        _("Marketing Opted Out At"),
        null=True,
        blank=True,
        help_text=_(
            "Set when the customer unsubscribed from all marketing email "
            "(the one-click link in a marketing email). Every marketing "
            "send skips the account while this is set."
        ),
    )
    loyalty_tier = models.ForeignKey(
        "loyalty.LoyaltyTier",
        related_name="users",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        # UserAccount lives in SHARED schema; LoyaltyTier lives in
        # TENANT schemas. PostgreSQL cannot enforce FKs across schemas,
        # so this is an ORM-only relation. Tier resolution happens
        # inside the active tenant's schema_context.
        db_constraint=False,
        verbose_name=_("Loyalty Tier"),
    )
    subscriptions: RelatedManager[UserSubscription]
    #: Only on a row the agent's customer list annotates.
    order_count: int
    last_order_at: datetime | None

    language_code = models.CharField(
        _("Language"),
        max_length=10,
        default=settings.LANGUAGE_CODE,
        help_text=_("Preferred language for emails and UI messages."),
    )
    whats_new_seen_at = models.DateTimeField(
        _("What's New Seen At"),
        default=timezone.now,
        db_default=Now(),
        help_text=_(
            "Entries published after this timestamp count as unread for "
            "this user."
        ),
    )
    # Written only where a staff member's authenticator app changes
    # (``admin.staff_mfa``): a part of what every session is checked
    # against, so a new value ends the sessions made before it, in every
    # store. Empty for a store's customers.
    security_stamp = models.CharField(
        _("Security stamp"),
        max_length=32,
        blank=True,
        default="",
        db_default="",
        editable=False,
        help_text=_(
            "Changes when a staff member's authenticator app does, which "
            "ends the sessions opened before."
        ),
    )

    objects: UserAccountManager = UserAccountManager()
    #: The tier the row held before this save (``loyalty.signals``).
    _original_loyalty_tier_id: int | None
    emailaddress_set: RelatedManager[EmailAddress]
    addresses: RelatedManager[UserAddress]

    USERNAME_FIELD: str = "email"
    REQUIRED_FIELDS: ClassVar[list[str]] = []

    class Meta(TypedModelMeta):
        verbose_name = _("User Account")
        verbose_name_plural = _("User Accounts")
        ordering = ["-created_at"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(fields=["email"], name="user_account_email_ix"),
            BTreeIndex(fields=["username"], name="user_account_username_ix"),
            BTreeIndex(fields=["is_active"], name="user_account_is_active_ix"),
            BTreeIndex(fields=["is_staff"], name="user_account_is_staff_ix"),
            BTreeIndex(fields=["country"], name="user_account_country_ix"),
            BTreeIndex(fields=["region"], name="user_account_region_ix"),
            GinIndex(
                name="user_account_identity_gin_ix",
                fields=["email", "username"],
                opclasses=["gin_trgm_ops"] * 2,
            ),
            GinIndex(
                name="user_account_name_gin_ix",
                fields=["first_name", "last_name"],
                opclasses=["gin_trgm_ops"] * 2,
            ),
            GinIndex(
                name="user_account_location_gin_ix",
                fields=["city", "zipcode", "address", "place"],
                opclasses=["gin_trgm_ops"] * 4,
            ),
            BTreeIndex(fields=["total_xp"], name="user_account_total_xp_ix"),
        ]

    def has_proven(self, address: str) -> bool:
        """Whether *address* is one the account verified. allauth marks it
        so before it moves the account's email to it. In ``public`` there are
        platform identities only and no table of verified addresses."""
        return (
            db.connection.schema_name != get_public_schema_name()
            and EmailAddress.objects.filter(
                user=self, email__same_mailbox=address, verified=True
            ).exists()
        )

    def moved_unproven(self, previous: str) -> None:
        # Capitals alone leave the mailbox, and its consents, where they are.
        if fold_mailbox(previous) != fold_mailbox(self.email):
            ask_again_at_new_address(self.pk)

    def clean(self) -> None:
        super().clean()
        # The form the row is saved in, before anything asks the database
        # whether the address is taken.
        self.email = normalise_address(self.email)

    @classmethod
    def from_db(cls, *args: Any, **kwargs: Any) -> UserAccount:
        account = super().from_db(*args, **kwargs)
        account._note_stored_photo()
        return account

    def refresh_from_db(
        self,
        using: str | None = None,
        fields: Iterable[str] | None = None,
        from_queryset: Any = None,
    ) -> None:
        if fields is not None:
            fields = frozenset(fields)
        super().refresh_from_db(
            using=using, fields=fields, from_queryset=from_queryset
        )
        if fields is None or "image" in fields:
            self._note_stored_photo()

    def _note_stored_photo(self) -> None:
        """Remember the photo this instance was loaded with. A deferred one
        is noted when it loads (``refresh_from_db``).

        After a save not known to have committed, what a reload reads may be
        that save's own write, so it is taken as stored only once the current
        transaction commits.
        """
        if "image" not in self.__dict__:
            return
        note = partial(setattr, self, "_stored_photo", self.image.name or "")
        if self.__dict__.get("_stored_photo", "") is None:
            transaction.on_commit(note, using=self._state.db)
        else:
            note()

    def _photo_changed(self) -> bool:
        """Whether this instance was given another photo since it was loaded,
        or last saved one. One it saved in a transaction still open, or
        rolled back, counts as changed: what the row holds is not known
        (``_stored_photo`` is None)."""
        if "image" not in self.__dict__:
            return False
        return not self.image._committed or (
            (self.image.name or "") != self.__dict__.get("_stored_photo")
        )

    def _refuse_outside_its_schema(self) -> None:
        """A platform account is written in the public schema only."""
        if (
            is_platform_identity(self)
            and db.connection.schema_name != get_public_schema_name()
        ):
            raise RuntimeError(
                "A platform account is written in the public schema only."
            )

    def delete(self, *args: Any, **kwargs: Any):
        self._refuse_outside_its_schema()
        return super().delete(*args, **kwargs)

    def save(
        self, *, update_fields: Iterable[str] | None = None, **kwargs: Any
    ) -> None:
        """Save, writing the photo and the address only when this instance
        changed them.

        An instance loaded before another request's upload still names the
        photo that upload replaced. Written back, it would put a removed file
        on the account and have the one in use removed. An address written
        back would undo a change of it and lose the refusals that went along,
        ``recorded_marketing_refusal`` has a writer of its own
        (``AddressOwnerModel``), and a ``security_stamp`` written back would
        bring ended sessions to life. So an update names its fields, and it raises
        ``NotUpdated`` for an account erased meanwhile instead of inserting it
        again.

        The photo an update replaces is recorded for removal in the same
        transaction, read under the row's lock: it is the one the update
        really replaces, not the one this instance was loaded with.
        """
        self._refuse_outside_its_schema()
        using = kwargs.get("using") or router.db_for_write(
            type(self), instance=self
        )
        if update_fields is not None:
            # Read more than once below, and it may be a generator.
            update_fields = frozenset(update_fields)
        changed = self._photo_changed()
        updates = not (
            self._state.adding or self.pk is None or kwargs.get("force_insert")
        )
        if updates:
            if update_fields is None:
                deferred = self.get_deferred_fields()
                update_fields = {
                    field.name
                    for field in self._meta.concrete_fields
                    if not field.primary_key and field.attname not in deferred
                } - {"recorded_marketing_refusal", "security_stamp"}
                if not self._address_changed():
                    update_fields.discard("email")
            if not changed:
                update_fields = set(update_fields) - _PHOTO_FIELDS
        if not changed or (
            update_fields is not None and "image" not in update_fields
        ):
            super().save(update_fields=update_fields, **kwargs)
            return
        with transaction.atomic(using=using):
            replaced = updates and (
                type(self)
                ._base_manager.using(using)
                .select_for_update(no_key=True)
                .filter(pk=self.pk)
                .values_list("image", flat=True)
                .first()
            )
            super().save(update_fields=update_fields, **kwargs)
            stored = self.image.name or ""
            if replaced and replaced != stored:
                photo_removal.record_photo_removal(replaced)
            # Known again once it commits. Until then neither name is safe to
            # compare with: the loaded one would hide a change back to it in
            # this transaction, the saved one a save that is rolled back.
            self._stored_photo = None
            transaction.on_commit(
                partial(setattr, self, "_stored_photo", stored), using=using
            )

    def __str__(self):
        """The person's name, because this is what STAFF read.

        Every admin surface that renders a user through a relation —
        the Blog Author page's ``user`` field, autocomplete results,
        FK columns, log entries — calls this. Returning the username
        showed an operator ``Paok1441`` where the account plainly holds
        "Webside Admin", and the admin columns that matter had each
        worked around it locally (``obj.user.full_name or
        obj.user.username``, the blog and cart admins). That
        precedence belongs here, once, so a surface nobody has hand-
        patched still reads as a person.

        Username stays the fallback for an account with no name filled
        in, and email the last resort: both are identifying, and a blank
        label in a dropdown is unusable.
        """
        return self.full_name or self.username or self.email

    def _get_session_auth_hash(self, secret: str | None = None) -> str:
        """What a session is checked against on every request: Django's hash
        of the password, over the security stamp too. Django's two public
        methods (the current secret's hash, and each fallback secret's) both
        come here. An empty stamp gives Django's own value."""
        return salted_hmac(
            "django.contrib.auth.models.AbstractBaseUser.get_session_auth_hash",
            f"{self.password}{self.security_stamp}",
            secret=secret,
            algorithm="sha256",
        ).hexdigest()

    def get_full_name(self):
        return self.full_name

    def get_short_name(self):
        return self.username

    @property
    def staff_label(self) -> str:
        """The account as staff read it: first name and last initial.

        Falls back to the username for an account with no name, never to
        the email address: the label goes into staff emails and
        changelists, where an address is personal data nobody needs.
        """
        first = (self.first_name or "").strip()
        last = (self.last_name or "").strip()
        if not first and not last:
            return self.username or ""
        initial = f" {last[0]}." if last else ""
        return f"{first}{initial}".strip()

    # Django permissions belong to platform identities only
    # (``tenant.membership.is_platform_identity``). A tenant-schema row
    # is a customer record, so neither its flags nor any stored grant
    # mean anything here; gating these methods keeps PermissionsMixin's
    # superuser short-circuit and ModelBackend from reading them, for DRF
    # and the admin alike. Platform identities resolve through the role
    # backend (``tenant.auth_backends``) as before.
    def has_perm(self, perm, obj=None):
        return is_platform_identity(self) and super().has_perm(perm, obj)

    def has_module_perms(self, app_label):
        return is_platform_identity(self) and super().has_module_perms(
            app_label
        )

    def get_all_permissions(self, obj=None):
        if not is_platform_identity(self):
            return set()
        return super().get_all_permissions(obj)

    def get_user_permissions(self, obj=None):
        if not is_platform_identity(self):
            return set()
        return super().get_user_permissions(obj)

    def get_group_permissions(self, obj=None):
        if not is_platform_identity(self):
            return set()
        return super().get_group_permissions(obj)

    @property
    def active_subscriptions(self):
        return self.subscriptions.filter(
            status=UserSubscription.SubscriptionStatus.ACTIVE
        ).select_related("topic")

    @property
    def subscription_preferences(self):
        prefs = {}
        for sub in self.subscriptions.select_related("topic"):
            prefs[sub.topic.slug] = (
                sub.status == UserSubscription.SubscriptionStatus.ACTIVE
            )
        return prefs

    @property
    def loyalty_level(self) -> int:
        xp_per_level = store_setting("LOYALTY_XP_PER_LEVEL")
        return 1 + (self.total_xp // xp_per_level)

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def main_image_path(self) -> str:
        # Delegate to the shared helper so the path is tenant-aware
        # (``media/{schema}/uploads/users/…``). The hardcoded
        # ``media/uploads/users/…`` literal always returned the legacy
        # pre-multi-tenant flat path and 404'd on every tenant.
        return image_to_media_path(self.image)
