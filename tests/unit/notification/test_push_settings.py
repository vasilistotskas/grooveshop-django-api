"""A push setting the sender could not use is refused at boot."""

import importlib

import pytest
from django.core.exceptions import ImproperlyConfigured

import settings.integrations as settings_module


def reload_with(monkeypatch, hosts):
    monkeypatch.setenv("PUSH_SERVICE_HOSTS", hosts)
    return importlib.reload(settings_module)


def test_exact_names_and_subdomain_names(monkeypatch):
    module = reload_with(monkeypatch, "Push.Example.com, .push.example.org")
    assert module.PUSH_SERVICE_HOSTS == (
        "push.example.com",
        ".push.example.org",
    )


@pytest.mark.parametrize(
    "hosts",
    [
        "",
        ".com",
        "localhost",
        "https://push.example.com",
        "push.example.com/path",
        "push.example.com:443",
        "*.push.example.com",
        "push.example.com,.org",
    ],
)
def test_anything_else_is_refused(monkeypatch, hosts):
    with pytest.raises(ImproperlyConfigured, match="PUSH_SERVICE_HOSTS"):
        reload_with(monkeypatch, hosts)


@pytest.mark.parametrize("seconds", ["0", "-1"])
def test_a_notice_must_live_for_a_while(monkeypatch, seconds):
    monkeypatch.setenv("PUSH_TTL_SECONDS", seconds)
    with pytest.raises(ImproperlyConfigured, match="PUSH_TTL_SECONDS"):
        importlib.reload(settings_module)
