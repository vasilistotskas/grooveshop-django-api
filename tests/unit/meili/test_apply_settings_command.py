"""The ``meilisearch_apply_settings`` command is deploy infrastructure:
the grooveshop-infrastructure PreSync job runs it on every rollout. This
guard exists because the command was once deleted as "dead code" - its
only consumer lives in another repository - which broke the deploy
pipeline's prepare hook.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from unittest.mock import patch

from django.core.management import call_command


@dataclass
class _FakeTenant:
    """Stand-in for a ``Tenant`` row.

    The command now iterates tenant OBJECTS, not schema names, because
    ``iter_tenant_contexts`` enters ``tenant_context`` — the only one of
    the two django-tenants context managers that puts the real row on
    ``connection.tenant``, which is where every per-tenant credential is
    read from. A name is all these tests need off it.
    """

    schema_name: str


@contextmanager
def _fake_tenant_context(tenant):
    """Swap ``connection.schema_name`` without touching the database.

    Assigning it directly is only safe because every collaborator in
    these tests is patched, so nothing re-enters a real context manager
    and strands the value; it is restored either way.
    """
    from django.db import connection

    previous = connection.schema_name
    connection.schema_name = tenant.schema_name
    try:
        yield
    finally:
        connection.schema_name = previous


def test_update_meili_settings_ensures_index_with_primary_key_first():
    """The settings call must be preceded by create_index — a settings
    task auto-creates a missing index WITHOUT a primaryKey, after which
    every document addition fails. This is the exact order of events on
    a brand-new tenant (PreSync apply_settings before any sync)."""
    from unittest.mock import MagicMock, call, patch

    from product.models.product import ProductTranslation

    with patch("meili.models._client") as mock_client:
        manager = MagicMock()
        manager.attach_mock(mock_client.create_index, "create_index")
        manager.attach_mock(mock_client.with_settings, "with_settings")
        mock_client.tasks = []

        ProductTranslation.update_meili_settings()

        index_name = ProductTranslation.get_meili_index_name()
        primary_key = ProductTranslation._meilisearch["primary_key"]
        assert manager.mock_calls[0] == call.create_index(
            index_name, primary_key
        )
        assert manager.mock_calls[1] == call.with_settings(
            index_name=index_name,
            index_settings=ProductTranslation.get_meili_settings(),
        )


def test_apply_settings_command_exists_and_updates_both_indexes():
    with (
        patch(
            "product.models.product.ProductTranslation.update_meili_settings"
        ) as product_update,
        patch(
            "blog.models.post.BlogPostTranslation.update_meili_settings"
        ) as blog_update,
        patch(
            "builder.models.BuilderPageText.update_meili_settings"
        ) as page_update,
        patch(
            "page_config.models.ContentPageTranslation.update_meili_settings"
        ) as content_update,
    ):
        call_command("meilisearch_apply_settings")
    assert product_update.called
    assert blog_update.called
    assert page_update.called
    assert content_update.called


def test_apply_settings_updates_every_indexed_model():
    with (
        patch(
            "product.models.product.ProductTranslation.update_meili_settings"
        ) as product_update,
        patch(
            "blog.models.post.BlogPostTranslation.update_meili_settings"
        ) as blog_update,
        patch(
            "builder.models.BuilderPageText.update_meili_settings"
        ) as page_update,
        patch(
            "page_config.models.ContentPageTranslation.update_meili_settings"
        ) as content_update,
    ):
        call_command("meilisearch_apply_settings")
    assert product_update.call_count == 1
    assert blog_update.call_count == 1
    assert page_update.call_count == 1
    assert content_update.call_count == 1


def test_index_argument_takes_any_indexed_model_name():
    with (
        patch(
            "product.models.product.ProductTranslation.update_meili_settings"
        ) as product_update,
        patch(
            "blog.models.post.BlogPostTranslation.update_meili_settings"
        ) as blog_update,
        patch(
            "builder.models.BuilderPageText.update_meili_settings"
        ) as page_update,
        patch(
            "page_config.models.ContentPageTranslation.update_meili_settings"
        ) as content_update,
    ):
        call_command("meilisearch_apply_settings", "--index", "BuilderPageText")
    assert page_update.call_count == 1
    assert not product_update.called
    assert not blog_update.called
    assert not content_update.called

    with (
        patch(
            "product.models.product.ProductTranslation.update_meili_settings"
        ) as product_update,
        patch(
            "blog.models.post.BlogPostTranslation.update_meili_settings"
        ) as blog_update,
        patch(
            "builder.models.BuilderPageText.update_meili_settings"
        ) as page_update,
        patch(
            "page_config.models.ContentPageTranslation.update_meili_settings"
        ) as content_update,
    ):
        call_command(
            "meilisearch_apply_settings", "--index", "ContentPageTranslation"
        )
    assert content_update.call_count == 1
    assert not product_update.called
    assert not blog_update.called
    assert not page_update.called


def test_a_failing_tenant_does_not_stop_the_remaining_ones():
    """The PreSync hook must attempt every store before it gives up.

    ``self._failures`` is built once per RUN, but the raise used to sit
    in the per-schema handler — so the first tenant whose index update
    failed aborted the loop, and every store after it was left on the
    settings drift this command exists to prevent (the drift that "once
    made every ?sort= product query 500"). Worse, the list is shared:
    once tenant A had failed, tenant B raised on A's entry even if B
    itself succeeded.
    """
    import pytest
    from django.core.management.base import CommandError

    from meili.management.commands import meilisearch_apply_settings

    with (
        patch.object(
            meilisearch_apply_settings.Command,
            "get_target_tenants",
            return_value=[_FakeTenant("alpha"), _FakeTenant("beta")],
        ),
        patch("django_tenants.utils.tenant_context", _fake_tenant_context),
        patch(
            "product.models.product.ProductTranslation.update_meili_settings",
            side_effect=[RuntimeError("boom"), None],
        ) as product_update,
        patch(
            "blog.models.post.BlogPostTranslation.update_meili_settings"
        ) as blog_update,
        patch("builder.models.BuilderPageText.update_meili_settings"),
        patch(
            "page_config.models.ContentPageTranslation.update_meili_settings"
        ),
        pytest.raises(CommandError) as excinfo,
    ):
        call_command("meilisearch_apply_settings")

    assert product_update.call_count == 2, (
        "aborted before the second tenant was attempted"
    )
    assert blog_update.call_count == 2
    assert "boom" in str(excinfo.value)


def test_the_failure_names_the_schema_that_is_still_drifted():
    """An entry naming only the index does not say which store to fix."""
    import pytest
    from django.core.management.base import CommandError

    from meili.management.commands import meilisearch_apply_settings

    with (
        patch.object(
            meilisearch_apply_settings.Command,
            "get_target_tenants",
            return_value=[_FakeTenant("alpha"), _FakeTenant("beta")],
        ),
        patch("django_tenants.utils.tenant_context", _fake_tenant_context),
        patch(
            "product.models.product.ProductTranslation.update_meili_settings",
            side_effect=RuntimeError("boom"),
        ),
        patch("blog.models.post.BlogPostTranslation.update_meili_settings"),
        patch("builder.models.BuilderPageText.update_meili_settings"),
        patch(
            "page_config.models.ContentPageTranslation.update_meili_settings"
        ),
        pytest.raises(CommandError) as excinfo,
    ):
        call_command("meilisearch_apply_settings")

    message = str(excinfo.value)
    assert "alpha/ProductTranslation" in message
    assert "beta/ProductTranslation" in message


def test_an_unknown_index_argument_fails_the_command():
    """It used to print "Unknown index" and then exit 0, applying nothing."""
    import pytest
    from django.core.management.base import CommandError

    with (
        patch(
            "product.models.product.ProductTranslation.update_meili_settings"
        ) as product_update,
        patch(
            "blog.models.post.BlogPostTranslation.update_meili_settings"
        ) as blog_update,
        pytest.raises(CommandError, match="Unknown index"),
    ):
        call_command("meilisearch_apply_settings", "--index", "Nope")

    assert not product_update.called
    assert not blog_update.called


def test_no_active_tenants_exits_with_its_own_returncode(db):
    """``--all-tenants`` with no tenants is "nothing to do", not "failed".

    The grooveshop-infrastructure PreSync job branches on this exact
    code to keep a fresh bring-up, a rebuilt namespace or a DR restore
    deployable while still surfacing genuine Meilisearch failures. Both
    conditions used to exit 1, so the job could only guess — and it
    guessed "no active tenants yet", printing that reassuring line over
    real errors. Pinned here because the consumer is in another repo and
    cannot fail this suite.
    """
    import pytest
    from django.core.management.base import CommandError

    from core.management.tenant_mixin import NO_ACTIVE_TENANTS_RETURNCODE
    from tenant.models import Tenant

    # ESTABLISH the precondition; do not assert it. Asserting it is what
    # failed on CI run 34046677730: this test DB is seeded with an active
    # tenant, and a local DB that predated that seed passed happily.
    #
    # ``update()`` deliberately, not ``save()`` — ``TenantMixin.save()``
    # creates the schema and replays every migration when the schema is
    # absent, on UPDATE as well as on insert. A queryset update never
    # reaches it. The surrounding test transaction rolls this back.
    deactivated = Tenant.objects.exclude(schema_name="public").update(
        is_active=False
    )
    assert (
        not Tenant.objects.filter(is_active=True)
        .exclude(schema_name="public")
        .exists()
    ), f"deactivated {deactivated}, yet an active tenant remains"

    with pytest.raises(CommandError) as excinfo:
        call_command("meilisearch_apply_settings", "--all-tenants")

    assert excinfo.value.returncode == NO_ACTIVE_TENANTS_RETURNCODE
    assert excinfo.value.returncode != 1, (
        "must stay distinguishable from a genuine failure"
    )


def test_genuine_failure_keeps_the_default_returncode(db):
    """The other half of the contract: a real failure must NOT borrow
    the no-tenants code, or the PreSync job would swallow it."""
    import pytest
    from django.core.management.base import CommandError

    from core.management.tenant_mixin import NO_ACTIVE_TENANTS_RETURNCODE

    with (
        patch(
            "product.models.product.ProductTranslation.update_meili_settings",
            side_effect=RuntimeError("meili unreachable"),
        ),
        patch(
            "blog.models.post.BlogPostTranslation.update_meili_settings",
        ),
        patch("builder.models.BuilderPageText.update_meili_settings"),
        patch(
            "page_config.models.ContentPageTranslation.update_meili_settings"
        ),
        pytest.raises(CommandError) as excinfo,
    ):
        call_command("meilisearch_apply_settings")

    assert excinfo.value.returncode == 1
    assert excinfo.value.returncode != NO_ACTIVE_TENANTS_RETURNCODE
    assert "meili unreachable" in str(excinfo.value)
