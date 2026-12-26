"""Formatted text in the admin reads in the dark theme.

``dark:prose-invert`` is in no stylesheet the admin loads (Unfold ships the
colours and not the class), so ``src/static/css/admin.css`` sets each colour of
``.prose`` itself. The names come from the installed Unfold: an update that adds
one fails here.
"""

from __future__ import annotations

import re
from importlib.resources import files
from pathlib import Path

ADMIN_CSS = Path("src/static/css/admin.css")
UNFOLD_CSS = files("unfold") / "static" / "unfold" / "css" / "styles.css"


def test_every_colour_of_formatted_text_has_its_dark_one():
    unfold = UNFOLD_CSS.read_text(encoding="utf-8")
    colours = set(re.findall(r"--tw-prose-invert-([a-z-]+):", unfold))
    assert "body" in colours

    rule = re.search(
        r"\.dark \.prose \{([^}]*)\}", ADMIN_CSS.read_text(encoding="utf-8")
    )
    assert rule is not None
    assert (
        set(
            re.findall(
                r"--tw-prose-([a-z-]+): var\(--tw-prose-invert-\1\);", rule[1]
            )
        )
        == colours
    )


def test_no_markup_relies_on_the_class_that_does_not_exist():
    found = [
        str(path)
        for folder in ("src",)
        for pattern in ("*.html", "*.py")
        for path in Path(folder).rglob(pattern)
        if "prose-invert" in path.read_text(encoding="utf-8")
    ]
    assert found == []
