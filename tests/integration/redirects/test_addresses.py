"""What staff may write: a redirect stays on the store."""

from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError

from redirects.addresses import read_source, read_target
from redirects.paths import editable
from tests.integration.redirects.conftest import HOST

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    ("raw", "stored"),
    [
        ("  /Old-Page/  ", "/old-page"),
        ("/%CF%80%CE%B1%CE%BB%CE%B9%CF%8C/", "/παλιό"),
        (f"https://{HOST}/Shop/", "/shop"),
        (f"HTTP://{HOST.upper()}:443/shop", "/shop"),
    ],
)
def test_an_old_address_is_stored_normalised(tenant, raw, stored):
    assert read_source(raw) == stored


@pytest.mark.parametrize(
    "raw",
    [
        "/100%25",
        "/a%3Fb%23c",
        "/my%20file.pdf",
        "/a%C2%A0b",
        "/%CF%80%CE%B1%CE%BB%CE%B9%CF%8C",
    ],
)
def test_a_stored_old_address_reads_back_as_itself(tenant, raw):
    stored = read_source(raw)

    assert read_source(editable(stored)) == stored


@pytest.mark.parametrize(
    ("raw", "stored"),
    [
        ("/Products/12/Shoe", "/Products/12/Shoe"),
        ("/search?query=a%26b#top", "/search?query=a%26b#top"),
        ("/νέο", "/νέο"),
        (f"https://{HOST}", "/"),
        (f"https://{HOST}/a?b=1#c", "/a?b=1#c"),
    ],
)
def test_a_new_address_is_stored_as_written(tenant, raw, stored):
    assert read_target(raw) == stored


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("//evil.example", "not_a_store_path"),
        ("https://evil.example/a", "not_a_store_path"),
        (f"https://{HOST}@evil.example/a", "not_a_store_path"),
        (f"https://{HOST}.evil.example/a", "not_a_store_path"),
        (f"https://{HOST}//evil.example", "not_a_store_path"),
        (f"//{HOST}/a", "not_a_store_path"),
        ("https://[", "not_a_store_path"),
        ("javascript:alert(1)", "not_a_store_path"),
        ("evil.example", "not_a_store_path"),
        ("", "not_a_store_path"),
        ("/\\evil.example", "invalid_address"),
        ("/\t/evil.example", "invalid_address"),
        ("/a b", "invalid_address"),
        ("/%2F%2Fevil.example", "not_a_store_path"),
        ("/%2Fevil.example", "not_a_store_path"),
        ("/%5Cevil.example", "not_a_store_path"),
        ("/a/../b", "not_a_store_path"),
        ("/a/%2e%2e/b", "not_a_store_path"),
        ("/100%", "invalid_encoding"),
        ("/a?q=%zz", "invalid_encoding"),
        ("/a%00", "invalid_encoding"),
        ("/" + "a" * 2000, "address_too_long"),
    ],
)
def test_a_new_address_is_refused(tenant, raw, code):
    with pytest.raises(ValidationError) as refused:
        read_target(raw)

    assert refused.value.code == code


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("/", "source_is_home"),
        (f"https://{HOST}/", "source_is_home"),
        ("/?p=123", "source_has_query"),
        ("/shop?x=1", "source_has_query"),
        ("/shop#x", "source_has_query"),
        (f"https://{HOST}/shop?x=1", "source_has_query"),
        ("https://evil.example/shop", "not_a_store_path"),
        ("//shop", "not_a_store_path"),
        ("/%2Fshop", "not_a_store_path"),
        ("/100%", "invalid_encoding"),
        ("/" + "a" * 512, "address_too_long"),
    ],
)
def test_an_old_address_is_refused(tenant, raw, code):
    with pytest.raises(ValidationError) as refused:
        read_source(raw)

    assert refused.value.code == code
