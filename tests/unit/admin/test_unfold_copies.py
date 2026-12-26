"""The templates of Unfold's that this project keeps a changed copy of.

A copy goes on answering for Unfold's template after an upgrade changed it,
so an upgrade that touches one fails here. Then: compare the two versions of
Unfold's template, take the change into ours, and write the new digest.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import unfold
from django.conf import settings

ORIGINALS = Path(unfold.__file__).parent / "templates"
COPIES = Path(settings.SRC_DIR) / "core/templates"

#: The SHA-256 of each template as Unfold ships it.
COPIED_FROM = {
    "admin/base_site.html": (
        "50eb1e71a0b2729ca7ff280934828eecc42d0c526e1effbeafcdfe9b3695637d"
    ),
    "admin/change_list_results.html": (
        "26fc8ca89818d58f750c45a2ad1c88795654b29104c37defa8c928a782135529"
    ),
    "unfold/helpers/change_list_headers.html": (
        "554b2efdc837d861098d58d1ba4ef827e35eec2a099fad49cb00c881fd406d85"
    ),
    "unfold/helpers/tab_items.html": (
        "0da44e07a35a68aa05bbb1a4b7fc6a24651fe11ce175552b57884e3decf801c3"
    ),
}

#: Pages written here from the start, which only answer at the same name.
PAGES_OF_OUR_OWN = {"admin/index.html", "admin/login.html"}

#: Those that extend the one they answer for, and fill a block of it: an
#: upgrade reaches them by itself.
EXTENSIONS = {"admin/change_form.html": "after_related_objects"}


def test_every_copy_is_listed():
    """A template of the same name as one of Unfold's own helpers or lists
    hides it."""
    ours = {
        str(path.relative_to(COPIES))
        for folder in ("admin", "unfold")
        for path in (COPIES / folder).rglob("*.html")
    }
    theirs = {
        str(path.relative_to(ORIGINALS)) for path in ORIGINALS.rglob("*.html")
    }
    assert ours & theirs - PAGES_OF_OUR_OWN - set(EXTENSIONS) == set(
        COPIED_FROM
    )


@pytest.mark.parametrize(("name", "block"), sorted(EXTENSIONS.items()))
def test_an_extension_fills_a_block_that_unfold_has(name, block):
    ours = (COPIES / name).read_text()
    assert ours.startswith(f'{{% extends "{name}" %}}')
    assert f"{{% block {block} %}}{{{{ block.super }}}}" in ours
    assert f"{{% block {block} %}}" in (ORIGINALS / name).read_text()


@pytest.mark.parametrize("name", sorted(COPIED_FROM))
def test_unfolds_template_is_the_one_that_was_copied(name):
    original = (ORIGINALS / name).read_bytes()
    assert hashlib.sha256(original).hexdigest() == COPIED_FROM[name]
