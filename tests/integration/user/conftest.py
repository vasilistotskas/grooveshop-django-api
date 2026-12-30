from __future__ import annotations

from functools import partial
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.db import models, transaction

from tests.utils.model_fields import model_field
from tests.utils.profile_photos import Services
from tests.utils.staff import store_tenant

# Bound before the suite's fixture runs callbacks at once: a photo is removed
# only once the change that dropped it has committed.
_ON_COMMIT = transaction.on_commit


@pytest.fixture
def subject(db):
    """The account whose erasure a test is about."""
    return get_user_model().objects.create_user(
        email="subject@example.gr",
        password="pw",
        username="subject",
        first_name="Real",
        last_name="Person",
    )


@pytest.fixture
def storage():
    image_field = model_field(get_user_model(), "image")
    assert isinstance(image_field, models.FileField)
    return image_field.storage


@pytest.fixture
def services(settings, storage):
    """media-stream and Cloudflare configured, and recorded instead of
    called."""
    settings.MEDIA_STREAM_INTERNAL_URL = "http://media-stream"
    settings.MEDIA_STREAM_INTERNAL_SECRET = "internal-secret"
    settings.MEDIA_STREAM_BASE_URL = "https://assets.example.shop"
    settings.CLOUDFLARE_PLATFORM_ZONE_ID = "zone-1"
    settings.CLOUDFLARE_PLATFORM_API_TOKEN = "cf-token"
    settings.CLOUDFLARE_PLATFORM_ZONE_NAME = "example.shop"
    store_tenant("public")
    # A removal run refuses a store without its media folder, which no test
    # has to have made before.
    Path(storage.location).mkdir(parents=True, exist_ok=True)
    fake = Services()
    with patch("requests.post", side_effect=fake.post):
        yield fake


@pytest.fixture
def committed(monkeypatch, django_capture_on_commit_callbacks):
    """A block whose commit runs what was queued on it."""
    monkeypatch.setattr(transaction, "on_commit", _ON_COMMIT)
    return partial(django_capture_on_commit_callbacks, execute=True)
