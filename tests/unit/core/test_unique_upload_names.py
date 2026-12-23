"""Every public file field gives each upload a name of its own (#1216).

A freed name given to the next upload would show the old image wherever a
cache still holds it (``core.utils.files.unique_upload_name``).
"""

from __future__ import annotations

import re

import pytest
from django.apps import apps
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import models

from blog.factories.post import BlogPostFactory
from builder.factories import MediaAssetFactory
from core.unreferenced_files import survey
from pay_way.factories import PayWayFactory
from tenant.storage import TenantPrivateFileSystemStorage
from tests.integration.builder.test_media import image_bytes

RANDOM = r"[0-9a-f]{32}"


def _public_file_fields() -> dict[str, models.FileField]:
    """Every file field whose files are served, but django-extra-settings'
    own: no declared setting holds a file
    (``test_every_file_field_is_swept_or_private``)."""
    return {
        f"{model._meta.label}.{column.name}": column
        for model in apps.get_models()
        if model._meta.app_label != "extra_settings"
        for column in model._meta.concrete_fields
        if isinstance(column, models.FileField)
        and not isinstance(column.storage, TenantPrivateFileSystemStorage)
    }


#: Its name holds nothing of the upload's (``user_photo_upload_to``).
PHOTO = "user.UserAccount.image"
FIELDS = _public_file_fields()
READABLE = sorted(FIELDS.keys() - {PHOTO})


def _name(label: str, filename: str) -> str:
    column = FIELDS[label]
    return column.generate_filename(column.model(), filename)


@pytest.mark.parametrize("label", READABLE)
def test_an_upload_keeps_its_readable_part_and_gets_a_name_of_its_own(label):
    first, second = _name(label, "shoes.png"), _name(label, "shoes.png")

    assert first != second
    for name in (first, second):
        folder, _, own = name.rpartition("/")
        assert folder.startswith("uploads/")
        assert re.fullmatch(rf"shoes-{RANDOM}\.png", own)


@pytest.mark.parametrize("label", sorted(FIELDS))
def test_the_longest_name_fits_its_column_with_the_random_part_whole(label):
    """The storage would cut the end of a name too long for the column, which
    is the random part."""
    column = FIELDS[label]
    name = _name(label, "a" * 300 + ".jpeg")

    assert len(name) <= column.max_length
    assert (
        column.storage.get_available_name(name, max_length=column.max_length)
        == name
    )


def test_a_profile_photo_shows_nothing_of_the_uploads_name():
    assert "maria" not in _name(PHOTO, "maria.png")


@pytest.mark.django_db
class TestAStoredUpload:
    @pytest.fixture(autouse=True)
    def media(self, tmp_path, settings) -> None:
        settings.MEDIA_ROOT = str(tmp_path / "media")

    @staticmethod
    def _upload(name: str = "Κόκκινα παπούτσια.png") -> SimpleUploadedFile:
        return SimpleUploadedFile(name, image_bytes(), "image/png")

    def test_the_sweep_finds_every_one_that_is_shown(self):
        post = BlogPostFactory(image=None)
        post.image = self._upload()
        post.save()
        pay_way = PayWayFactory(icon=self._upload())
        asset = MediaAssetFactory(file=self._upload())
        replaced = post.image.name
        post.image = self._upload()
        post.save()

        found = survey()

        shown = {post.image.name, pay_way.icon.name, asset.file.name}
        assert shown <= {file.name for file in found.files}
        assert [file.name for file in found.unreferenced] == [replaced]
        assert found.unsearchable == []

    def test_an_edit_leaves_a_stored_file_its_name(self):
        post = BlogPostFactory(image=None)
        type(post).objects.filter(pk=post.pk).update(
            image="uploads/blog/before.png"
        )
        post.refresh_from_db()

        post.slug = "another"
        post.save()

        post.refresh_from_db()
        assert post.image.name == "uploads/blog/before.png"
