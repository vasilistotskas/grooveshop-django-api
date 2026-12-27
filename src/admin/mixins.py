"""Reusable admin mixins."""

from __future__ import annotations

import functools
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from typing import Any, ClassVar

from django.apps import apps
from django.conf import settings
from django.contrib import messages
from django.contrib.admin import AdminSite, helpers, site
from django.contrib.admin.options import (
    ActionLocation,
    InlineModelAdmin,
)
from django.contrib.admin.options import ModelAdmin as DjangoModelAdmin
from django.contrib.admin.utils import unquote
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.forms.models import _get_foreign_key
from django.http import HttpRequest, HttpResponseNotAllowed
from django.urls import path, reverse
from django.utils.translation import gettext as _
from django_tenants.utils import get_public_schema_name
from djstripe import utils
from unfold.admin import ModelAdmin as UnfoldModelAdmin
lazy from djstripe.admin.views import ConfirmCustomAction

from admin.docs import active_language_code, admin_guide_url
from admin.features import (
    PLACEMENTS,
    Gate,
    Kind,
    Placement,
    StoreFeatures,
    store_features,
)
from core.models import lock_trees_of
from tenant.app_labels import shared_only_app_labels
from tenant.membership import is_platform_superuser
from tenant.role_scopes import REFERENCE_DATA_APP_LABELS


class PostOnlyActionsModelAdmin(UnfoldModelAdmin):
    """A list, row or detail action acts only on a POST, unless it reads.

    Unfold serves each of those actions at a URL of its own and renders its
    button as a link, so a plain GET of that URL would run the action's
    body. An action with a ``dialog`` is safe: Unfold shows the form on a
    GET and calls the body only with the form posted back. Any other
    action answers 405 to a non-POST request, unless the admin names it in
    ``read_actions``: a download or a redirect to a filtered list (the ACS
    voucher download can also stamp the label as printed, and stays a GET
    so the browser can download the file).
    ``tests/unit/admin/test_actions_confirm.py`` fails for an action that is
    neither.
    """

    read_actions: ClassVar[frozenset[str]] = frozenset()

    def get_unfold_action(self, action):
        unfold_action = super().get_unfold_action(action)
        routed = (
            *self._extract_action_names(self.actions_list),
            *self._extract_action_names(self.actions_row),
            *self._extract_action_names(self.actions_detail),
        )
        if (
            action not in routed
            or action in self.read_actions
            or unfold_action.dialog
        ):
            return unfold_action
        method = unfold_action.method

        @functools.wraps(method)
        def post_only(request, *args, **kwargs):
            if request.method != "POST":
                return HttpResponseNotAllowed(["POST"])
            return method(request, *args, **kwargs)

        unfold_action.method = post_only
        return unfold_action


class RowLockedOnSaveAdmin(DjangoModelAdmin):
    """A save of the change page holds the row from before it is read to the
    commit, as the API's ``PUT``/``PATCH`` does
    (``core.api.views.LockObjectForUpdateMixin``): what another transaction
    writes meanwhile waits, or is what the form reads and judges
    (``admin.older_page``).

    A write elsewhere that takes another lock before this row's is named in
    ``lock_first``: taken the other way round, two saves at once would each
    wait for the other.

    ``no_key``: a row that only refers to this one (an order line, an
    accepted text) is written without waiting.
    """

    def lock_first(self, request: HttpRequest, pk: str) -> None:
        """Take the locks that the row's other writers take before its own.
        Those of the trees on the page are taken before these."""

    def possible_inlines(self) -> Iterable[type[InlineModelAdmin]]:
        """Every section a page of this model may show, for one that was
        opened earlier (``admin.gone_sections``) and for the locks of a save.
        An admin whose ``get_inlines`` adds sections to ``inlines`` names them
        here too."""
        return self.inlines

    @contextmanager
    def row_locked(
        self, request: HttpRequest, object_id: str
    ) -> Generator[None]:
        # The forms write in it what a page opened now would post.
        request.POST = request.POST.copy()
        with transaction.atomic():
            lock_trees_of(
                self.model,
                *(inline.model for inline in self.possible_inlines()),
            )
            pk = unquote(object_id)
            try:
                self.lock_first(request, pk)
                self.model._base_manager.select_for_update(no_key=True).filter(
                    pk=pk
                ).first()
            except ValueError, ValidationError:
                pass  # a malformed key: ``get_object`` answers "not found"
            yield

    def changeform_view(
        self, request, object_id=None, form_url="", extra_context=None
    ):
        if request.method != "POST" or object_id is None:
            return super().changeform_view(
                request, object_id, form_url, extra_context
            )
        with self.row_locked(request, object_id):
            return super().changeform_view(
                request, object_id, form_url, extra_context
            )


class NotAddedByHandMixin(DjangoModelAdmin):
    """The code writes these rows: what happened, what was computed, what
    another service answered. A row typed into a form has none of that behind
    it, and where every field is read-only its save could only fail."""

    def has_add_permission(self, request) -> bool:
        return False


class ReadOnlyRecordMixin(NotAddedByHandMixin):
    """Rows that staff read and never write."""

    def has_change_permission(self, request, obj=None) -> bool:
        return False


class RetentionNoticeMixin(DjangoModelAdmin):
    """Say, above the list, how long the store keeps these rows, so the page
    that holds the personal data states when it goes."""

    list_before_template = "admin/retention_notice.html"

    def retention_notice(self) -> str:
        """The sentence, from the store's own setting."""
        raise NotImplementedError

    def changelist_view(self, request, extra_context=None):
        return super().changelist_view(
            request,
            {
                **(extra_context or {}),
                "retention_notice": self.retention_notice(),
            },
        )


class AdminFooterMixin(AdminSite):
    """The footer every admin site renders (``admin/footer.html``).

    The running release (support starts with "which version?"), the
    help site, and the API docs for platform superusers - the only
    people who read them. Lives in a mixin because both sites render
    it.
    """

    #: The URL name of the API docs on this site's URLconf, if it has any.
    api_docs_url_name: str | None = None

    def each_context(self, request):
        context = super().each_context(request)
        links = []
        if help_url := admin_guide_url("/admin/", active_language_code()):
            links.append({"title": _("Help & Guides"), "link": help_url})
        if self.api_docs_url_name and is_platform_superuser(request.user):
            links.append(
                {
                    "title": _("API docs"),
                    "link": reverse(self.api_docs_url_name),
                }
            )
        context["admin_footer"] = {
            "version": settings.RELEASE_VERSION,
            "links": links,
        }
        return context


# ``tenant`` is SHARED-only but is NOT withheld from a store's admin.
# ``TenantAdmin.get_queryset`` scopes a store operator to their own row
# and ``get_readonly_fields`` allowlists
# ``role_scopes.TENANT_SELF_EDITABLE_FIELDS`` — branding, socials, pixels,
# carrier credentials. That is the merchant self-service surface, so
# hiding the app would remove a feature rather than a leak.
STORE_SELF_SERVICE_APP_LABELS: frozenset[str] = frozenset({"tenant"})


class IsSuperuserOnlyModelAdmin(DjangoModelAdmin):
    """Hide a ModelAdmin entirely from non-superusers.

    The sidebar/permission callback approach hides the menu entry, but a
    staff user could still reach the changelist by typing the URL. This
    mixin gates every admin permission method so the model becomes
    invisible and unreachable for anyone who isn't `is_superuser=True`.

    Each check runs the bases' own guard FIRST (``BaseModelAdmin``'s
    tenant-host withholding, a read-only admin's refusals) and then
    requires a superuser, so both apply and a withheld model answers
    before the user is even looked at.
    """

    @staticmethod
    def _is_superuser(request) -> bool:
        return bool(request.user.is_authenticated and request.user.is_superuser)

    def has_module_permission(self, request) -> bool:
        return super().has_module_permission(request) and self._is_superuser(
            request
        )

    def has_view_permission(self, request, obj=None) -> bool:
        return super().has_view_permission(request, obj) and self._is_superuser(
            request
        )

    def has_add_permission(self, request) -> bool:
        return super().has_add_permission(request) and self._is_superuser(
            request
        )

    def has_change_permission(self, request, obj=None) -> bool:
        return super().has_change_permission(
            request, obj
        ) and self._is_superuser(request)

    def has_delete_permission(self, request, obj=None) -> bool:
        return super().has_delete_permission(
            request, obj
        ) and self._is_superuser(request)


class StripeMirrorModelAdmin(IsSuperuserOnlyModelAdmin):
    """dj-stripe's admin pages: a platform superuser's, nobody else's.

    dj-stripe mirrors a store's Stripe account into its schema. The
    store's payments run through its orders (``order.payments.payment``);
    only the platform reads or works the mirror (the sidebar's "Stripe" menu
    is a superuser's). ``tenant.role_scopes`` grants no store role anything on
    it, and this keeps the pages a superuser's whoever else holds a
    permission.

    It also closes the one URL no permission reached. dj-stripe serves its
    own actions (resync, sync all, cancel a subscription) at
    ``action/<action_name>/<model_name>/`` under each of its admins
    (``djstripe.admin.actions.CustomActionMixin``), behind the admin login
    and nothing else, and runs the action on whichever model the URL
    names. Here that URL runs an action only where the changelist would:
    the admin of the model it names must let the request open its
    changelist and must offer it the action (``get_actions``, which
    applies an action's ``allowed_permissions``).
    """

    def get_actions(self, request, action_location=ActionLocation.CHANGE_LIST):
        """dj-stripe's admins override ``get_actions`` with Django 5's
        signature (``djstripe.admin.actions.CustomActionMixin`` and four
        of its model admins), which Django 6 reports with a
        ``RemovedInDjango2028Warning`` on every changelist. Their actions
        are changelist actions, so the change form gets none, as Django
        gives an override of the old signature. Delete once dj-stripe
        accepts ``action_location``."""
        if action_location != ActionLocation.CHANGE_LIST:
            return {}
        return super().get_actions(request)

    def get_urls(self):
        custom_action = path(
            "action/<str:action_name>/<str:model_name>/",
            self.admin_site.admin_view(self.custom_action_view),
            name="djstripe_custom_action",
        )
        return [
            custom_action,
            *(
                url
                for url in super().get_urls()
                if getattr(url, "name", None) != "djstripe_custom_action"
            ),
        ]

    def custom_action_view(self, request, action_name: str, model_name: str):
        try:
            model = apps.get_app_config("djstripe").get_model(model_name)
        except LookupError:
            raise PermissionDenied from None
        target = self.admin_site._registry.get(model)
        if (
            target is None
            or not target.has_view_or_change_permission(request)
            or action_name not in target.get_actions(request)
        ):
            raise PermissionDenied
        return _confirm_stripe_custom_action()(
            request, action_name=action_name, model_name=model_name
        )


@functools.cache
def _confirm_stripe_custom_action():
    """dj-stripe's confirm view for its custom actions, whose
    ``form_invalid`` runs the action by indexing its tuple
    (``get_action(name)[0]``, ``djstripe/admin/views.py``), which Django 6
    reports with a ``RemovedInDjango2028Warning``. This one calls the
    action's ``func``. Delete once dj-stripe does."""

    class ConfirmStripeCustomAction(ConfirmCustomAction):
        def form_invalid(self, form):
            model_name = self.kwargs.get("model_name")
            action_name = self.kwargs.get("action_name")
            model = utils.get_model(model_name)
            pks = list(
                map(int, form.data.getlist(helpers.ACTION_CHECKBOX_NAME))
            )
            queryset = utils.get_queryset(pks, model_name)
            model_admin = site._registry.get(model)
            for msg in form.errors.values():
                messages.add_message(
                    self.request,
                    messages.ERROR,
                    msg.as_text(),
                    fail_silently=True,
                )
            assert model_admin is not None  # the page is its own
            action = model_admin.get_action(action_name)
            assert action is not None
            return action.func(model_admin, self.request, queryset)

    return ConfirmStripeCustomAction.as_view()


class WithheldOnTenantHostModelAdmin(DjangoModelAdmin):
    """Withhold a PLATFORM-owned model while serving a tenant host.

    The store admin registers every model, including the control plane's
    own (the platform site copies only those — ``register_platform_models``).
    ``django_site`` lives only in ``public``, so opening it on
    ``api.<store>.gr/admin`` lists every store's domain — five rows, one
    per tenant — dressed as that merchant's own page. Reported from
    production 2026-09-12. ``core_cachepurgelog`` is worse: 146 rows
    recording every purge across the estate, actor column included.
    (The Cache page's embedded "recent activity" panel is separately
    scoped by ``CachePurgeLog.objects.visible_here()``; this changelist
    is NOT — it is withheld instead, which is why both exist.)

    Gated on ``request.tenant`` and it withholds only when it POSITIVELY
    knows a real tenant is being served. Keying on
    ``connection.schema_name`` instead would fire during tests,
    management commands and Celery work, where no tenant is bound, and
    deny valid changelists.

    ``has_module_permission`` returning False is what removes the model
    from the app list, so one mechanism closes the navigation AND the
    typed URL; the remaining methods make the direct URL a clean 403
    rather than a page of another store's data.

    Only a platform superuser ever reached these anyway — no store role
    is granted a permission on a ``PLATFORM_ONLY_APP_LABELS`` app — so
    this is about an operator landing on the wrong console, not about a
    merchant seeing data they could otherwise reach.
    """

    def _withheld_on_tenant_host(self, request) -> bool:
        tenant = getattr(request, "tenant", None)
        if tenant is None:
            return False
        schema = getattr(tenant, "schema_name", None)
        if schema is None or schema == get_public_schema_name():
            return False

        if self.model._meta.app_label in STORE_SELF_SERVICE_APP_LABELS:
            return False
        return self.model._meta.app_label in set(shared_only_app_labels())

    def has_module_permission(self, request) -> bool:
        if self._withheld_on_tenant_host(request):
            return False
        return super().has_module_permission(request)

    def has_view_permission(self, request, obj=None) -> bool:
        # Reference data stays READABLE: a store's own forms pick a
        # country or region from it (the autocomplete endpoint checks
        # the target admin's view permission). Everything else of the
        # platform's is refused outright.
        if (
            self._withheld_on_tenant_host(request)
            and self.model._meta.app_label not in REFERENCE_DATA_APP_LABELS
        ):
            return False
        return super().has_view_permission(request, obj)

    def has_add_permission(self, request) -> bool:
        if self._withheld_on_tenant_host(request):
            return False
        return super().has_add_permission(request)

    def has_change_permission(self, request, obj=None) -> bool:
        if self._withheld_on_tenant_host(request):
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None) -> bool:
        if self._withheld_on_tenant_host(request):
            return False
        return super().has_delete_permission(request, obj)


def _without_fields(fields, hidden: set[str]) -> list:
    """``fields`` of a fieldset minus ``hidden``; a row (a nested tuple)
    that loses all its fields goes too."""
    kept = []
    for entry in fields:
        if isinstance(entry, (list, tuple)):
            if row := _without_fields(entry, hidden):
                kept.append(tuple(row))
        elif entry not in hidden:
            kept.append(entry)
    return kept


class FeatureGatedModelAdmin(DjangoModelAdmin):
    """Show a model's pages, and the feature surfaces on them, by the one
    rule of ``admin.features``.

    The model's own page: ``FEATURE_SURFACES`` names the feature that
    owns it and whether it is setup or records. ``has_module_permission``
    and the four object permissions all answer from that, so the sidebar,
    the ⌘K palette and the dashboard (built from ``has_module_permission``)
    omit a page the store cannot use and holds nothing for, and a typed
    URL to it is refused rather than merely not linked. Off the plan, what
    a store still holds is read-only; a record is only added while its
    feature is live.

    Fields and list filters of other features on this model's admin are
    declared in ``feature_gates``.
    """

    feature_gates: tuple[Gate, ...] = ()

    def _page_placement(self, request) -> Placement | None:
        if request is None:
            return None
        return PLACEMENTS.get(self.model._meta.label)

    def _page_shown(self, request, placement: Placement) -> bool:
        features = store_features(request)
        label = self.model._meta.label
        return features.shows(
            request,
            placement.feature,
            kind=placement.kind,
            has_data=lambda: features.has_rows(label),
        )

    def has_module_permission(self, request) -> bool:
        placement = self._page_placement(request)
        if placement is not None and not self._page_shown(request, placement):
            return False
        return super().has_module_permission(request)

    def has_view_permission(self, request, obj=None) -> bool:
        placement = self._page_placement(request)
        if placement is not None and not self._page_shown(request, placement):
            return False
        return super().has_view_permission(request, obj)

    def has_add_permission(self, request) -> bool:
        placement = self._page_placement(request)
        if placement is not None and not (
            self._page_shown(request, placement)
            and store_features(request).may_create(
                placement.feature, placement.kind
            )
        ):
            return False
        return super().has_add_permission(request)

    def has_change_permission(self, request, obj=None) -> bool:
        placement = self._page_placement(request)
        if placement is not None and not (
            self._page_shown(request, placement)
            and store_features(request).may_modify(placement.feature)
        ):
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None) -> bool:
        placement = self._page_placement(request)
        if placement is not None and not (
            self._page_shown(request, placement)
            and store_features(request).may_modify(placement.feature)
        ):
            return False
        return super().has_delete_permission(request, obj)

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if not self.feature_gates:
            return fieldsets
        features = store_features(request)
        hidden = {
            name
            for gate in self.feature_gates
            if not features.gate_shows(request, self.model, gate, obj)
            for name in gate.fields
        }
        if not hidden:
            return fieldsets
        kept = []
        for title, options in fieldsets:
            fields = _without_fields(options["fields"], hidden)
            if fields or not set(options["fields"]) & hidden:
                kept.append((title, {**options, "fields": tuple(fields)}))
        return kept

    def get_list_filter(self, request):
        entries = super().get_list_filter(request)
        if not self.feature_gates:
            return entries
        features = store_features(request)
        hidden = [
            entry
            for gate in self.feature_gates
            if not features.gate_shows(request, self.model, gate)
            for entry in gate.filters
        ]
        return [entry for entry in entries if entry not in hidden]


class FeatureInline(InlineModelAdmin):
    """An inline that belongs to a feature (``feature``): shown while the
    feature is live, or when the parent object has rows of it. With the
    feature off the rows are there to read: no row is added, and off the
    plan none is changed either. Django drops an inline with no
    permission at all, so its tab goes without touching ``get_inlines``.
    """

    feature: str

    #: Its permissions are the person's own, whatever became of the feature:
    #: for a section that left a page somebody has open
    #: (``admin.gone_sections``).
    apart_from_its_feature = False

    def _inline_shown(self, request, obj) -> bool:
        features = store_features(request)

        def has_rows() -> bool:
            if obj is None or obj.pk is None:
                return False
            fk = _get_foreign_key(
                self.parent_model, self.model, fk_name=self.fk_name
            )
            return self.model._default_manager.filter(**{fk.name: obj}).exists()

        key = ("inline", type(self), getattr(obj, "pk", None))
        return features.remember(
            key,
            lambda: features.shows(
                request, self.feature, kind=Kind.RECORD, has_data=has_rows
            ),
        )

    def _feature_lets(
        self,
        request: HttpRequest,
        obj: Any,
        allows: Callable[[StoreFeatures], bool] = lambda _features: True,
    ) -> bool:
        """Whether the feature shows the section and *allows* this."""
        return self.apart_from_its_feature or (
            self._inline_shown(request, obj) and allows(store_features(request))
        )

    def _may_modify(self, features: StoreFeatures) -> bool:
        return features.may_modify(self.feature)

    def _may_create(self, features: StoreFeatures) -> bool:
        return features.may_create(self.feature, Kind.RECORD)

    def has_view_permission(self, request, obj=None) -> bool:
        return self._feature_lets(request, obj) and super().has_view_permission(
            request, obj
        )

    def has_add_permission(self, request, obj=None) -> bool:
        return self._feature_lets(
            request, obj, self._may_create
        ) and super().has_add_permission(request, obj)

    def has_change_permission(self, request, obj=None) -> bool:
        return self._feature_lets(
            request, obj, self._may_modify
        ) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None) -> bool:
        return self._feature_lets(
            request, obj, self._may_modify
        ) and super().has_delete_permission(request, obj)
