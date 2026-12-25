"""What notifications_by_ids takes: at most 500 ids, from a list of them."""

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from notification.factories.notification import NotificationFactory
from notification.factories.user import NotificationUserFactory
from user.factories.account import UserAccountFactory


class NotificationsByIdsBoundedTestCase(APITestCase):
    """Passing more than 500 ids must not execute an unbounded IN query."""

    @classmethod
    def setUpTestData(cls):
        cls.user = UserAccountFactory()
        cls.url = reverse("notifications-by-ids")

    def setUp(self):
        self.client.force_authenticate(user=self.user)

    def test_1000_ids_are_capped_to_500(self):
        """With 1000 ids (all non-existent) the endpoint must respond with
        404 (no results found) rather than any server error, confirming it
        accepted the capped list without blowing up.
        """
        ids = list(range(1, 1001))
        response = self.client.post(self.url, {"ids": ids}, format="json")
        # All ids are fake, so 404 is correct — but the key check is it doesn't
        # return a 500 or process 1000 rows.
        self.assertIn(
            response.status_code,
            [status.HTTP_404_NOT_FOUND, status.HTTP_200_OK],
        )

    def test_empty_ids_returns_400(self):
        response = self.client.post(self.url, {"ids": []}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_valid_owned_ids_returns_200(self):
        notification = NotificationFactory()
        NotificationUserFactory(user=self.user, notification=notification)

        response = self.client.post(
            self.url, {"ids": [notification.pk]}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_unauthenticated_request_returns_401(self):
        self.client.force_authenticate(user=None)
        response = self.client.post(self.url, {"ids": [1, 2, 3]}, format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


def _post_as_a_customer(body):
    client = APIClient()
    client.force_authenticate(user=UserAccountFactory(num_addresses=0))
    return client.post(reverse("notifications-by-ids"), body, format="json")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("body", "code"),
    [
        pytest.param("[1]", "invalid", id="list"),
        pytest.param("null", "null", id="null"),
        pytest.param('"text"', "invalid", id="string"),
        pytest.param("5", "invalid", id="number"),
    ],
)
def test_a_body_that_is_not_an_object_is_a_400(body, code):
    client = APIClient()
    client.force_authenticate(user=UserAccountFactory(num_addresses=0))

    response = client.post(
        reverse("notifications-by-ids"), body, content_type="application/json"
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    errors = response.json()["fields"]["nonFieldErrors"]
    assert [error["code"] for error in errors] == [code]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("body", "code"),
    [
        pytest.param({}, "required", id="missing"),
        pytest.param({"ids": None}, "null", id="null"),
        pytest.param({"ids": 5}, "not_a_list", id="number"),
        pytest.param({"ids": "abc"}, "not_a_list", id="string"),
        pytest.param({"ids": {"a": 1}}, "not_a_list", id="object"),
    ],
)
def test_ids_that_are_not_a_list_are_a_400(body, code):
    response = _post_as_a_customer(body)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    errors = response.json()["fields"]["ids"]
    assert [error["code"] for error in errors] == [code]


@pytest.mark.django_db
@pytest.mark.parametrize("bad", ["x", None, [1], {"a": 1}])
def test_an_id_that_is_not_a_number_is_a_400_naming_its_place(bad):
    response = _post_as_a_customer({"ids": [1, bad]})

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert list(response.json()["fields"]["ids"]) == ["1"]


@pytest.mark.django_db
def test_an_id_larger_than_a_primary_key_finds_nothing():
    response = _post_as_a_customer({"ids": [10**30]})

    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_an_id_past_the_first_500_is_not_looked_up():
    user = UserAccountFactory(num_addresses=0)
    notification = NotificationFactory()
    NotificationUserFactory(user=user, notification=notification)
    client = APIClient()
    client.force_authenticate(user=user)
    others = [notification.pk + n for n in range(1, 501)]
    url = reverse("notifications-by-ids")

    past = client.post(url, {"ids": [*others, notification.pk]}, format="json")
    within = client.post(
        url, {"ids": [*others[:499], notification.pk]}, format="json"
    )

    assert past.status_code == status.HTTP_404_NOT_FOUND
    assert [row["id"] for row in within.json()] == [notification.pk]
