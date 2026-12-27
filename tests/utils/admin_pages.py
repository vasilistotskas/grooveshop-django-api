"""A change page opened and saved by a person, as a browser does it, for a test
that has something else change in between."""

from __future__ import annotations

from django.test import Client
from django.urls import reverse

from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.admin_forms import browser_posts
from user.factories import UserAccountFactory


def signed_in() -> Client:
    client = Client(headers={"accept-language": "en"})
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    return client


def page_of(row) -> str:
    meta = row._meta
    return reverse(
        f"admin:{meta.app_label}_{meta.model_name}_change", args=[row.pk]
    )


def open_page(client: Client, row) -> dict[str, list[str]]:
    response = client.get(page_of(row))
    assert response.status_code == 200
    return browser_posts(response)


def save_page(client: Client, row, posts, **typed):
    return client.post(
        page_of(row),
        {**posts, **{name.replace("__", "-"): v for name, v in typed.items()}},
    )


def row_of(posts, prefix: str, pk: int) -> str:
    [at] = [
        name.removesuffix("-id")
        for name, values in posts.items()
        if name.startswith(f"{prefix}-")
        and name.endswith("-id")
        and values == [str(pk)]
    ]
    return at
