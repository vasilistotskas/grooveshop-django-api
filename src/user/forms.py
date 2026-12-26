from __future__ import annotations

from django import forms
from django.conf import settings
from django.contrib.auth.forms import UsernameField
from django.utils.translation import gettext_lazy as _
from unfold.forms import UserChangeForm, UserCreationForm
from unfold.widgets import UnfoldAdminTextInputWidget

from user.generators import UserNameGenerator
from user.models import UserAccount


class NullableUsernameField(UsernameField):
    """Django normalizes nonblank handles but expects a string even when blank."""

    def to_python(self, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return super().to_python(value)


class UserAccountChangeForm(UserChangeForm):
    class Meta(UserChangeForm.Meta):
        model = UserAccount
        field_classes = {"username": NullableUsernameField}


class UserAccountCreationForm(UserCreationForm):
    """Admin add-form that fills a blank username instead of storing NULL.

    ``UserAccountManager.create_user`` has always generated a handle
    from the email when none is supplied
    (``src/user/managers/account.py``), but the admin's add view builds a
    plain ModelForm and posts whatever is in the field — so the manager
    is bypassed and a blank field reaches the database as NULL.

    NULL is legal on this column, but it leaves
    ``UserAccount.get_short_name()`` returning ``None`` for that row,
    which Django renders as the literal string in a few admin surfaces.
    Generating the handle keeps admin-created accounts identical to
    signup-created ones.

    This is the other half of the blog-author problem. The field is
    optional and always was, but its help text read "Required.", so the
    site owner typed a person's display name into a machine handle and
    hit the validator's no-spaces rule. The help text is fixed on the
    model; this makes leaving it blank actually pleasant.
    """

    # Declared explicitly to replace Django's ``UsernameField``, whose
    # ``to_python`` does ``len(value)`` with no None guard. Django's own
    # ``User.username`` can never be null, so that is safe there — but
    # THIS column is ``null=True``, so submitting the field empty
    # crashed the admin add view with
    # ``TypeError: object of type 'NoneType' has no len()``.
    #
    # Which means "just leave it blank" was never actually available to
    # the operator: the help text said "Required.", and obeying it hit
    # the no-spaces validator while ignoring it hit a 500. Either way
    # you could not add a blog author.
    #
    # ``empty_value=""`` keeps a blank submission a string all the way
    # through ``clean_username`` below. The model's validator still runs
    # in ``_post_clean``, so a display name typed in here is still
    # rejected — deliberately: a handle with a space is not URL-safe.
    username = forms.CharField(
        label=_("Username"),
        required=False,
        empty_value="",
        max_length=settings.ACCOUNT_USERNAME_MAX_LENGTH,
        widget=UnfoldAdminTextInputWidget,
        help_text=UserAccount.username.field.help_text,
    )

    class Meta(UserCreationForm.Meta):
        # Django's ``UserCreationForm.Meta.model`` is ``auth.User``,
        # which is SWAPPED here — touching its manager raises
        # "Manager isn't available". The admin never hit that because
        # ``ModelAdmin.get_form`` runs the class through
        # ``modelform_factory(self.model, form=...)``, which replaces
        # the model behind the scenes. Declaring it makes the form
        # correct on its own terms rather than only inside the admin,
        # which is also what lets it be unit-tested directly.
        model = UserAccount
        fields = ("email", "username")

    def clean_username(self) -> str:
        """Generate a handle when the operator left the field empty.

        Done in ``clean_username`` rather than at save time so the
        generated value still passes through the form's uniqueness
        check — ``UserNameGenerator`` hashes the email into the handle,
        but a collision must surface as a form error, not an
        ``IntegrityError`` at commit.
        """
        username = (self.cleaned_data.get("username") or "").strip()
        if username:
            return username

        email = (self.cleaned_data.get("email") or "").strip()
        if not email:
            # No email to derive from — leave it empty and let the
            # email field's own "required" error be the one the
            # operator sees, rather than inventing a handle from
            # nothing.
            return ""

        self._username_was_generated = True
        return UserNameGenerator().generate_username(email)

    def validate_password_for_user(self, user, **kwargs) -> None:
        """Keep a GENERATED handle out of the similarity check.

        Django validates the password against the user's attributes,
        and by this point ``clean_username`` may have invented the
        handle. ``UserNameGenerator`` builds it from an adjective, a
        noun and a hash of the email, so it occasionally lands within
        ``UserAttributeSimilarityValidator``'s 0.7 threshold of the
        password — and the operator is then told their password is
        "too similar to the username" for a handle they never typed
        and cannot see. Nothing they change fixes it except the
        password, for a reason that is not true.

        Reproduced 1 run in 8 against a fixed password, which is also
        why CI failed intermittently on the blank-username tests.

        The email is deliberately still in scope: the user chose that,
        so a password resembling it is a real weakness they can act on.
        """
        if not getattr(self, "_username_was_generated", False):
            super().validate_password_for_user(user, **kwargs)
            return
        handle = user.username
        user.username = ""
        try:
            super().validate_password_for_user(user, **kwargs)
        finally:
            user.username = handle
