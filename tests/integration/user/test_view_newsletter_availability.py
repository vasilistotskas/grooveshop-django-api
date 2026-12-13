"""Availability read for the storefront newsletter form.

``GET /api/v1/user/subscription/newsletter`` answers whether the form can be
honoured together with the display name of the topic it would subscribe to, in
the request's language, so the storefront server can compose the consent
sentence.
"""

from __future__ import annotations

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from user.factories.subscription import SubscriptionTopicFactory
from user.models.subscription import SubscriptionTopic

pytestmark = pytest.mark.django_db

URL = reverse("user-subscription-newsletter")


@pytest.fixture
def client():
    return APIClient()


def _topic_with_names(
    *,
    slug: str,
    names: dict[str, str],
    category: str = SubscriptionTopic.TopicCategory.NEWSLETTER,
    is_active: bool = True,
    is_default: bool = False,
) -> SubscriptionTopic:
    topic = SubscriptionTopic.objects.create(
        slug=slug,
        category=category,
        is_active=is_active,
        is_default=is_default,
    )
    for language_code, name in names.items():
        topic.set_current_language(language_code)
        topic.name = name
        topic.save()
    return topic


class TestNewsletterAvailabilityName:
    @pytest.mark.parametrize(
        ("language", "expected_name"),
        [
            ("el", "Ενημερωτικό δελτίο"),
            ("en", "Store Newsletter"),
        ],
    )
    def test_default_topic_returns_name_in_request_language(
        self, client, language, expected_name
    ):
        _topic_with_names(
            slug="default-news",
            names={"el": "Ενημερωτικό δελτίο", "en": "Store Newsletter"},
            is_default=True,
        )

        response = client.get(URL, headers={"x-language": language})

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"available": True, "name": expected_name}

    @pytest.mark.parametrize(
        ("language", "expected_name"),
        [
            ("el", "Εβδομαδιαίες προσφορές"),
            ("en", "Weekly Deals"),
        ],
    )
    def test_named_active_newsletter_topic_returns_its_name(
        self, client, language, expected_name
    ):
        _topic_with_names(
            slug="default-news",
            names={"el": "Ενημερωτικό δελτίο", "en": "Store Newsletter"},
            is_default=True,
        )
        weekly = _topic_with_names(
            slug="weekly-deals",
            names={"el": "Εβδομαδιαίες προσφορές", "en": "Weekly Deals"},
        )

        response = client.get(
            URL, {"topic": weekly.pk}, headers={"x-language": language}
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"available": True, "name": expected_name}

    @pytest.mark.parametrize(
        ("stored_names", "request_language", "expected_name"),
        [
            ({"el": "Μόνο ελληνικά"}, "en", "Μόνο ελληνικά"),
            ({"en": "English only"}, "el", "English only"),
        ],
        ids=["en-falls-back-to-el", "el-falls-back-to-en"],
    )
    def test_missing_translation_uses_parler_fallback(
        self, client, stored_names, request_language, expected_name
    ):
        _topic_with_names(
            slug="single-lang",
            names=stored_names,
            is_default=True,
        )

        response = client.get(URL, headers={"x-language": request_language})

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"available": True, "name": expected_name}

    @pytest.mark.parametrize(
        "fields",
        [
            {"is_active": False},
            {"category": SubscriptionTopic.TopicCategory.ACCOUNT},
            {"category": SubscriptionTopic.TopicCategory.PROMOTIONAL},
        ],
        ids=["inactive", "account", "promotional"],
    )
    def test_inactive_or_non_newsletter_topic_is_unavailable_with_null_name(
        self, client, fields
    ):
        other = SubscriptionTopicFactory(
            **{
                "category": SubscriptionTopic.TopicCategory.NEWSLETTER,
                **fields,
            }
        )

        response = client.get(URL, {"topic": other.pk})

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"available": False, "name": None}

    def test_unknown_topic_is_unavailable_with_null_name(self, client):
        gone = SubscriptionTopicFactory(
            category=SubscriptionTopic.TopicCategory.NEWSLETTER
        )
        gone_id = gone.pk
        gone.delete()

        response = client.get(URL, {"topic": gone_id})

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"available": False, "name": None}

    def test_non_number_topic_is_unavailable_with_null_name(self, client):
        _topic_with_names(
            slug="default-news",
            names={"el": "Ενημερωτικό δελτίο", "en": "Store Newsletter"},
            is_default=True,
        )

        response = client.get(URL, {"topic": "weekly"})

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"available": False, "name": None}

    def test_no_default_topic_and_none_named_is_unavailable_with_null_name(
        self, client
    ):
        _topic_with_names(
            slug="not-default",
            names={"el": "Μη προεπιλεγμένο", "en": "Not default"},
        )

        response = client.get(URL)

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"available": False, "name": None}

    @pytest.mark.parametrize(
        "names",
        [{}, {"el": "", "en": ""}],
        ids=["no-translation", "empty-names"],
    )
    def test_a_topic_with_no_name_is_unavailable_with_null_name(
        self, client, names
    ):
        default = _topic_with_names(
            slug="unnamed-default", names=names, is_default=True
        )
        named = _topic_with_names(slug="unnamed-other", names=names)

        assert client.get(URL).json() == {"available": False, "name": None}
        assert client.get(URL, {"topic": named.pk}).json() == {
            "available": False,
            "name": None,
        }
        assert client.get(URL, {"topic": default.pk}).json() == {
            "available": False,
            "name": None,
        }

    def test_a_topic_blank_in_one_language_is_unavailable_in_every_language(
        self, client
    ):
        _topic_with_names(
            slug="half-named",
            names={"el": "Ενημερωτικό δελτίο", "en": ""},
            is_default=True,
        )

        for language in ("el", "en"):
            response = client.get(URL, headers={"x-language": language})
            assert response.json() == {"available": False, "name": None}

    def test_available_read_query_count(
        self, client, django_assert_num_queries
    ):
        _topic_with_names(
            slug="default-news",
            names={"el": "Ενημερωτικό δελτίο"},
            is_default=True,
        )

        # 2 queries for IsNewsletterEnabled (extra_settings) + 1 for the topic
        # + 1 for its prefetched translations; falling back from ``en`` to
        # ``el`` adds no extra query.
        with django_assert_num_queries(4):
            response = client.get(URL, headers={"x-language": "en"})

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "available": True,
            "name": "Ενημερωτικό δελτίο",
        }

    def test_unavailable_read_skips_translation_query(
        self, client, django_assert_num_queries
    ):
        # Ensure tenant search_path is already set before counting.
        client.get(URL)

        # 2 queries for IsNewsletterEnabled + 1 for the topic (no translation
        # prefetch when no topic is found).
        with django_assert_num_queries(3):
            response = client.get(URL)

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"available": False, "name": None}
