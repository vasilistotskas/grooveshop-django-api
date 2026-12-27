"""The development server's static files (``core.static_files``)."""

from __future__ import annotations

import pytest
from django.contrib import admin
from django.templatetags.static import static
from django.test import override_settings

from core.static_files import SourceStaticFilesStorage

ON_THE_DEVELOPMENT_SERVER = override_settings(
    STORAGES={
        "staticfiles": {
            "BACKEND": f"{SourceStaticFilesStorage.__module__}"
            f".{SourceStaticFilesStorage.__qualname__}"
        }
    }
)


@ON_THE_DEVELOPMENT_SERVER
@pytest.mark.parametrize(
    ("name", "address"),
    [
        ("css/admin.css", "/static/css/admin.css"),
        ("admin/", "/static/admin/"),
    ],
)
def test_a_file_that_is_there_is_linked(name, address):
    assert static(name) == address


@ON_THE_DEVELOPMENT_SERVER
def test_a_stylesheet_nobody_built_says_how_to_build_it(tmp_path):
    """An empty folder in place of the project's: a developer's own build
    does not decide this. Not through the ``settings`` fixture, which would
    put this module's storage back after the test, for every later one."""
    with (
        override_settings(STATICFILES_DIRS=[tmp_path]),
        pytest.raises(FileNotFoundError) as refusal,
    ):
        static("css/styles.css")

    assert str(refusal.value) == (
        "There is no static file 'css/styles.css'. The project's stylesheet "
        "is built, not committed: run `npm ci`, then `npm run build`."
    )


@ON_THE_DEVELOPMENT_SERVER
@pytest.mark.django_db
def test_every_file_the_admins_forms_ask_for_is_there():
    """Else its page would open in production alone, or nowhere. A form's
    filters ask the store whether a feature has data (``admin.features``,
    remembered for a while: whether this test asks turns on what ran before).
    """
    for model_admin in admin.site._registry.values():
        str(model_admin.media)
