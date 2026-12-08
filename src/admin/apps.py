from django.contrib.admin.apps import AdminConfig


class MyAdminConfig(AdminConfig):
    """The Unfold admin: the store admin site, the platform admin site, the
    dashboards and the reports.

    Models and entry points: ``docs/app-map.md``. Read
    ``docs/turnover-report.md`` and ``docs/profit-report.md`` for the
    reports.
    """

    default_site = "admin.admin.MyAdminSite"

    def ready(self):
        super().ready()
        # Importing the widget and alert modules registers their Unfold components
        # and their cached queries; connect the queries' invalidation.
        import admin.dashboard.platform
        import admin.dashboard.store.alerts
        import admin.dashboard.store.widgets  # noqa: F401
        from admin.dashboard.cache import connect_invalidation
        from admin.log_actors import patch_admin_history_actors
        from admin.signals import _connect_tenant_aware_last_login
        from admin.third_party import patch_djstripe_search_fields

        connect_invalidation()
        _connect_tenant_aware_last_login()
        patch_djstripe_search_fields()

        # Admin-log actors are PUBLIC identities while the log table is
        # per-tenant; resolve them across that boundary before render.
        patch_admin_history_actors()

        # Wrap the third-party admins (and register the system models'
        # own) once autodiscover has registered them, BEFORE the copy
        # below, so the platform site gets the same classes.
        from admin.system import override_third_party_admins

        override_third_party_admins()

        # Mirror the control-plane models onto the platform site. Must
        # run AFTER super().ready() so admin.autodiscover() has filled
        # the default registry we copy from.
        from admin.platform_site import register_platform_models

        register_platform_models()
