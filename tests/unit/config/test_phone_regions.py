"""``PHONENUMBER_SERVED_REGIONS`` refuses a value that would silently stop
the phone matcher from finding any number."""

from __future__ import annotations

import importlib
from collections.abc import Callable, Iterator

import pytest
from django.core.exceptions import ImproperlyConfigured

from settings import i18n as module


@pytest.fixture
def settings_module(monkeypatch) -> Iterator[Callable[..., object]]:
    def reload(**env: str) -> object:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        return importlib.reload(module)

    yield reload
    monkeypatch.undo()
    importlib.reload(module)


@pytest.mark.parametrize("value", ["", " ", ",", " , "])
def test_the_served_regions_are_never_empty(settings_module, value: str):
    with pytest.raises(ImproperlyConfigured, match="PHONENUMBER_SERVED"):
        settings_module(PHONENUMBER_SERVED_REGIONS=value)


@pytest.mark.parametrize("value", ["GR,XX", "Greece", "ZZ", "GR,,CY,12"])
def test_a_served_region_must_be_one_phonenumbers_knows(
    settings_module, value: str
):
    with pytest.raises(ImproperlyConfigured, match="PHONENUMBER_SERVED"):
        settings_module(PHONENUMBER_SERVED_REGIONS=value)


def test_regions_are_read_trimmed_and_upper_cased(settings_module):
    module = settings_module(PHONENUMBER_SERVED_REGIONS=" gr , cy ,de")

    assert module.PHONENUMBER_SERVED_REGIONS == ("GR", "CY", "DE")
