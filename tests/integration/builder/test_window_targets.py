"""A button that opens a window names one of its own page: a draft may hold
one that is gone, no release does."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from builder import scheduling
from builder.errors import DocumentInvalid
from builder.models import BuilderReference, ScheduleStatus
from builder.services import drafts, publishing
from tests.utils.builder import document, hero, reviewed_now, section

pytestmark = pytest.mark.django_db

HOME = "template:home"
POINTER = "/sections/a/settings/act/window"
PROBLEM = (
    POINTER,
    "reference_not_found",
    {"kind": "window", "target": "b"},
)


@pytest.fixture(autouse=True)
def buttons(catalogue, features_on):
    """The hero opens another hero, as the storefront's button a window."""
    block = next(b for b in catalogue.blocks if b["type"] == "hero")
    block["schema"]["properties"]["act"] = {
        "type": "object",
        "properties": {
            "window": {"type": "string", "x-builder-node": ["hero"]}
        },
    }


def save(admin, *others, revision=0):
    opener = section("hero@2", {"title": "x", "act": {"window": "b"}})
    return drafts.save_draft(
        admin,
        key=HOME,
        draft=document(("a", opener), *others),
        i18n={},
        expected_revision=revision,
    )


def publish(admin):
    return publishing.publish(admin, keys=[HOME], reviewed=reviewed_now(HOME))


def problems(caught) -> list[tuple]:
    return [(i.path, i.code, i.params) for i in caught.value.issues]


def test_a_window_of_the_page_is_published_and_is_no_record(admin):
    save(admin, ("b", hero()))

    publish(admin)

    assert not BuilderReference.objects.exists()


def test_one_that_was_deleted_is_saved_and_not_published(admin):
    save(admin, ("b", hero()))
    save(admin, revision=1)

    with pytest.raises(DocumentInvalid) as caught:
        publish(admin)

    assert problems(caught) == [PROBLEM]


def test_a_stored_version_without_its_window_is_not_released(admin):
    save(admin)
    version = drafts.create_checkpoint(admin, key=HOME)

    with pytest.raises(DocumentInvalid) as caught:
        publishing.publish_version(admin, key=HOME, number=version.number)

    assert problems(caught) == [PROBLEM]


def test_a_schedule_is_refused_when_it_is_made(admin):
    save(admin)

    with pytest.raises(DocumentInvalid) as caught:
        scheduling.schedule_publish(
            admin,
            keys=[HOME],
            reviewed=reviewed_now(HOME),
            when=timezone.now() + timedelta(hours=1),
        )

    assert problems(caught) == [PROBLEM]


def test_a_schedule_with_its_window_goes_live(admin):
    save(admin, ("b", hero()))
    schedule = scheduling.schedule_publish(
        admin,
        keys=[HOME],
        reviewed=reviewed_now(HOME),
        when=timezone.now() + timedelta(hours=1),
    )
    type(schedule).objects.update(
        scheduled_for=timezone.now() - timedelta(minutes=1)
    )

    scheduling.run_due()

    schedule.refresh_from_db()
    assert schedule.status == ScheduleStatus.PUBLISHED
