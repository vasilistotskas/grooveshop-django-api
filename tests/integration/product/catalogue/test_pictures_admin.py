"""What the pages of an import say of its pictures, and the button that
tries the missing ones again."""

from __future__ import annotations

from unittest import mock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from core.net.safe_fetch import FetchStatusError
from product.catalogue import imports
from product.models import CatalogueImport, CatalogueJob
from product.tasks import apply_catalogue_import, check_catalogue_import
from tenant.enum import TenantMembershipRole
from tests.integration.product.catalogue.sites import A, B, file_of, of
from tests.integration.product.catalogue.test_admin import (
    client_of,
    messages_of,
)
from tests.integration.product.catalogue.test_import_admin import (
    page,
    text,
    upload_page,
)
from tests.integration.product.catalogue.uploads import (
    apply_all,
    apply_the_rest,
    undone,
    uploaded,
)
from tests.utils.staff import store_staff

pytestmark = pytest.mark.usefixtures("media")

AGAIN = "Try the missing pictures again"


@pytest.fixture
def as_admin(tenant):
    return client_of(store_staff(tenant, role=TenantMembershipRole.ADMIN))


@pytest.fixture(autouse=True)
def queued():
    """The tasks queued; none runs."""
    with (
        mock.patch.object(check_catalogue_import, "apply_async"),
        mock.patch.object(apply_catalogue_import, "apply_async") as apply,
    ):
        yield apply


@pytest.fixture
def partly(owner, cup, sites) -> CatalogueImport:
    """An import with a picture that came and one that did not."""
    sites.there[B] = FetchStatusError(404, B)
    return apply_all(uploaded(owner, file_of(f"{A} | {B}")), owner)


@pytest.mark.parametrize(
    "chosen", [[], ["replace_pictures"], ["refetch_pictures"]]
)
def test_the_upload_asks_what_to_do_with_them(as_admin, cup, sites, chosen):
    form = text(as_admin.get(upload_page()))
    assert 'name="replace_pictures"' in form
    assert 'name="refetch_pictures"' in form

    with mock.patch.object(
        imports, "request_import", wraps=imports.request_import
    ) as request:
        as_admin.post(
            upload_page(),
            {
                "file": SimpleUploadedFile("list.csv", file_of(A)),
                **dict.fromkeys(chosen, "on"),
            },
        )

    asked = request.call_args.kwargs
    switches = ("replace_pictures", "refetch_pictures")
    assert [name for name in switches if asked[name]] == chosen


def test_the_preview_says_how_many_and_from_where(as_admin, owner, cup, sites):
    this = uploaded(owner, file_of(f"{A} | {B}"))

    shown = text(as_admin.get(page(this)))

    assert "2 pictures are fetched after the products." in shown
    assert "Pictures are fetched from: img.example.com (2)." in shown
    assert "The old pictures of a product go" not in shown
    assert AGAIN not in shown
    assert sites.asked == []


def test_the_preview_says_when_the_old_ones_go(as_admin, owner, cup, sites):
    this = uploaded(owner, file_of(A), replace_pictures=True)

    assert "The old pictures of a product go" in text(as_admin.get(page(this)))


def test_how_far_they_are(as_admin, owner, cup, sites):
    this = uploaded(owner, file_of(f"{A} | {B}"))
    imports.start_applying(
        this.job_id, owner, skip_errors=False, may_set_cost=False
    )
    before = text(as_admin.get(page(this)))
    while this.rows.all().waiting().exists():
        imports.apply_chunk(this.job_id)

    after = text(as_admin.get(page(this)))

    assert "0 of 1 products" in before
    assert "0 of 2 pictures" in after
    assert page(this, "stop") in after
    assert AGAIN not in after


def test_which_failed_and_why(as_admin, partly):
    shown = text(as_admin.get(page(partly) + "?show=pictures"))

    assert "Picture 2:" in shown
    assert f"The address answered 404. {B}" in shown
    assert "Picture 1:" not in shown
    assert AGAIN in shown


def test_try_the_missing_ones_again(
    as_admin, partly, cup, sites, queued, django_capture_on_commit_callbacks
):
    sites.there[B] = sites.there[A]
    sites.asked.clear()

    with django_capture_on_commit_callbacks(execute=True):
        response = as_admin.post(page(partly, "pictures"))

    assert response.url == page(partly)
    assert queued.call_args.kwargs["args"] == [partly.job_id]
    assert CatalogueJob.objects.get(pk=partly.job_id).status == "APPLYING"
    apply_the_rest(partly)
    assert sites.asked == [B]
    assert CatalogueJob.objects.get(pk=partly.job_id).status == "DONE"
    assert AGAIN not in text(as_admin.get(page(partly)))


def test_with_none_missing_there_is_nothing_to_try(
    as_admin, owner, cup, sites, queued
):
    this = apply_all(uploaded(owner, file_of(A)), owner)

    response = as_admin.post(page(this, "pictures"), follow=True)

    assert messages_of(response) == ["There are no pictures to try again."]
    queued.assert_not_called()
    assert of(cup) == [(A, True)]


def test_not_after_an_undo(as_admin, owner, partly, cup):
    undone(partly, owner)

    assert AGAIN not in text(as_admin.get(page(partly)))
    response = as_admin.post(page(partly, "pictures"), follow=True)
    assert messages_of(response) == ["There are no pictures to try again."]
    assert of(cup) == []


def test_who_may(tenant, as_admin, partly):
    staff = client_of(store_staff(tenant, role=TenantMembershipRole.STAFF))

    assert staff.post(page(partly, "pictures")).status_code == 403
    assert as_admin.get(page(partly, "pictures")).status_code == 405
    assert CatalogueJob.objects.get(pk=partly.job_id).status == "DONE"
