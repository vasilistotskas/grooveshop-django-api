"""``UserAccount.save`` writes the photo only when the instance changed it, and
records the one it replaced (``user.services.photo_removal``).

A request holding an account loaded earlier must not put back a photo that was
replaced since, and a save that was rolled back must be written again.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import DatabaseError, transaction

from tests.utils.concurrency import in_thread
from tests.utils.profile_photos import account, daily_run, recorded, upload
from user.services import photo_removal
from user.services.gdpr import anonymise_and_delete_user

User = get_user_model()

pytestmark = pytest.mark.django_db


def test_an_uploaded_photo_gets_a_random_name_and_keeps_its_extension():
    user = account(image=None)

    user.image.save("Maria Papadopoulou.JPG", ContentFile(b"photo"))

    folder, _, file = user.image.name.rpartition("/")
    stem, _, extension = file.partition(".")
    assert (folder, extension, len(stem)) == ("uploads/users", "jpg", 32)
    assert int(stem, 16) >= 0


@pytest.mark.parametrize("update_fields", [None, ["image", "first_name"]])
def test_a_stale_save_keeps_the_photo_uploaded_meanwhile(
    services, storage, committed, update_fields
):
    user = account()
    old = user.image.name
    stale = User.objects.get(pk=user.pk)
    with committed():
        upload(user, 30, 20)
    newest = user.image.name

    with committed():
        stale.first_name = "Eleni"
        stale.save(update_fields=update_fields)
    daily_run()

    stored = User.objects.get(pk=user.pk)
    assert (stored.first_name, stored.image.name) == ("Eleni", newest)
    assert (stored.image_width, stored.image_height) == (30, 20)
    assert storage.exists(newest)
    assert not storage.exists(old)


def test_a_photo_changed_on_a_stale_account_removes_the_one_it_replaced(
    services, committed
):
    user = account()
    first = user.image.name
    stale = User.objects.get(pk=user.pk)
    with committed():
        upload(user, 3, 2)
        upload(stale, 5, 4)

    stored = User.objects.get(pk=user.pk)
    assert stored.image.name == stale.image.name
    assert (stored.image_width, stored.image_height) == (5, 4)
    assert recorded() == {first, user.image.name}


def test_a_photo_set_on_an_account_loaded_without_it_removes_the_old_one(
    services, committed
):
    user = account()
    partial_row = User.objects.only("email").get(pk=user.pk)
    with committed():
        partial_row.image = None
        partial_row.save()

    assert not User.objects.get(pk=user.pk).image
    assert recorded() == {user.image.name}


def test_refreshing_an_account_takes_its_stored_photo_as_its_own(
    services, committed
):
    user = account()
    stale = User.objects.get(pk=user.pk)
    with committed():
        user.image.save("second.png", ContentFile(b"second"))
        stale.refresh_from_db()
        user.image.save("third.png", ContentFile(b"third"))
        stale.save()

    assert User.objects.get(pk=user.pk).image.name == user.image.name


def test_a_photo_whose_save_was_rolled_back_is_written_by_the_next(
    services, committed
):
    user = account()
    old = user.image.name
    with committed(), pytest.raises(RuntimeError), transaction.atomic():
        user.image.save("second.png", ContentFile(b"second"))
        raise RuntimeError("later step failed")
    assert User.objects.get(pk=user.pk).image.name == old

    with committed():
        user.save()

    assert User.objects.get(pk=user.pk).image.name == user.image.name != old
    assert recorded() == {old}


def test_a_photo_refreshed_before_a_rollback_is_written_by_the_next(
    services, committed
):
    user = account()
    old = user.image.name
    with committed(), pytest.raises(RuntimeError), transaction.atomic():
        user.image.save("second.png", ContentFile(b"second"))
        second = user.image.name
        user.refresh_from_db()
        raise RuntimeError("later step failed")
    assert User.objects.get(pk=user.pk).image.name == old

    with committed():
        user.save()

    assert User.objects.get(pk=user.pk).image.name == second
    assert recorded() == {old}


@pytest.mark.django_db(transaction=True)
def test_a_refresh_after_a_rollback_takes_the_stored_photo_as_its_own(
    services,
):
    user = account()
    with pytest.raises(RuntimeError), transaction.atomic():
        user.image.save("second.png", ContentFile(b"second"))
        raise RuntimeError("later step failed")
    user.refresh_from_db()
    other = User.objects.get(pk=user.pk)
    other.image.save("third.png", ContentFile(b"third"))

    user.save()

    assert User.objects.get(pk=user.pk).image.name == other.image.name


def test_update_fields_given_as_a_generator_writes_every_field_named(
    services, committed
):
    user = account()
    old = user.image.name

    with committed():
        user.first_name = "Eleni"
        user.image = ContentFile(b"new", name="new.jpg")
        user.save(update_fields=(name for name in ["first_name", "image"]))

    stored = User.objects.get(pk=user.pk)
    assert (stored.first_name, stored.image.name) == ("Eleni", user.image.name)
    assert recorded() == {old}


def test_a_photo_set_and_cleared_in_one_transaction_is_cleared(
    services, storage, committed
):
    """Loaded without a photo, the account ends as it was loaded."""
    user = User.objects.get(pk=account(image=None).pk)
    with committed(), transaction.atomic():
        user.image.save("second.png", ContentFile(b"second"))
        second = user.image.name
        user.image = None
        user.save()

    assert not User.objects.get(pk=user.pk).image
    assert recorded() == {second}

    daily_run()

    assert not storage.exists(second)


def test_a_photo_put_back_in_one_transaction_is_the_one_kept(
    services, storage, committed
):
    user = User.objects.get(pk=account().pk)
    old = user.image.name
    with committed(), transaction.atomic():
        user.image.save("second.png", ContentFile(b"second"))
        second = user.image.name
        user.image = old
        user.save()

    assert User.objects.get(pk=user.pk).image.name == old

    daily_run()

    assert storage.exists(old)
    assert not storage.exists(second)
    assert recorded() == {second}


def test_a_photo_whose_savepoint_was_rolled_back_is_written_by_the_next(
    services, committed
):
    user = User.objects.get(pk=account().pk)
    old = user.image.name
    with committed(), transaction.atomic():
        user.image.save("second.png", ContentFile(b"second"))
        second = user.image.name
        with pytest.raises(RuntimeError), transaction.atomic():
            user.image.save("third.png", ContentFile(b"third"))
            raise RuntimeError("later step failed")
        user.save()

    assert User.objects.get(pk=user.pk).image.name == user.image.name != second
    assert recorded() == {old, second}


def test_a_photo_is_not_replaced_when_its_removal_cannot_be_recorded(
    services, storage
):
    user = account()
    old = user.image.name
    new = storage.save("uploads/users/new.jpg", ContentFile(b"new"))

    user.image = new
    with (
        patch.object(
            photo_removal,
            "record_photo_removal",
            side_effect=DatabaseError("lock timeout"),
        ),
        pytest.raises(DatabaseError, match="lock timeout"),
    ):
        user.save()

    assert User.objects.get(pk=user.pk).image.name == old


@pytest.mark.parametrize("with_a_photo", [False, True])
def test_saving_an_account_erased_meanwhile_does_not_bring_it_back(
    services, committed, with_a_photo
):
    user = account()
    stale = User.objects.get(pk=user.pk)
    with committed():
        anonymise_and_delete_user(user)

    if with_a_photo:
        stale.image = None
    with pytest.raises(User.NotUpdated), transaction.atomic():
        stale.save()

    assert not User.objects.filter(pk=stale.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_the_photo_a_concurrent_upload_stored_is_the_one_recorded(services):
    """The other upload commits while this save waits for the row: what this
    save replaces is that photo, not the one it could read before."""
    user = account()
    first = user.image.name
    stale = User.objects.get(pk=user.pk)
    failures: list[BaseException] = []

    with transaction.atomic():
        user.image.save("second.png", ContentFile(b"second"))
        other = in_thread(
            lambda: stale.image.save("third.png", ContentFile(b"third")),
            failures,
        )
        waited = other.blocked_within(10)
    other.finish(30)

    assert failures == []
    assert waited
    assert User.objects.get(pk=user.pk).image.name == stale.image.name
    assert recorded() == {first, user.image.name}
