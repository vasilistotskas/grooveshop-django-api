"""Reads rendered admin pages in Chrome, in both themes, as a person sees them.

No server: the pages come from the test client, and Chrome's requests are
answered here, with those pages and the files Django's finders have. So the
database, the login and the port of a browser test are not needed, and every
page may come from another user or another site.

Each theme of a page is judged by axe's ``color-contrast`` rule and by
``contrast.js``, which reads what axe leaves undecided too, and then again by
the second, three times as fast, with the pointer on everything.

The project's stylesheet is built from the sources, as the image builds it
(``Dockerfile``): the committed ``css/styles.css`` is for development and may
lack a class that a template took since.
"""

from __future__ import annotations

import mimetypes
import re
import subprocess
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.staticfiles import finders
from playwright.sync_api import Page, Route, sync_playwright

NODE_MODULES = settings.BASE_DIR / "node_modules"
READING = Path(__file__).with_name("contrast.js").read_text(encoding="utf-8")
STYLESHEET = "css/styles.css"
WIDE = {"width": 1440, "height": 900}
PHONE = {"width": 390, "height": 844}
THEMES = ("light", "dark")

# A colour on its way to another one is neither. The pointer is on an element
# when this attribute is (the served stylesheets take both).
STILL = "*, ::before, ::after { transition: none !important }"
# when this attribute is (the served stylesheets take both); ``\\:hover``
# in the name of a class and ``@media (hover:hover)`` are no state.
HOVER = re.compile(rb"(?<!\\)(?<!\(hover):hover")
POINTED = b":is(:hover, [data-pointed])"
SWITCH_THEME = """theme => {
  Alpine.$data(document.documentElement).switchTheme(theme)
  return Alpine.nextTick()
}"""
POINT = """on => document.querySelectorAll('*').forEach(each =>
  each.toggleAttribute(
    'data-pointed', on && getComputedStyle(each).pointerEvents !== 'none'))"""
AXE = """async () => {
  const { violations } = await axe.run(document, {
    runOnly: ['color-contrast'], resultTypes: ['violations'], iframes: false,
  })
  return violations.flatMap(({ nodes }) => nodes.map(
    ({ target, any }) => `axe: ${any[0].message} in ${target.join(' ')}`))
}"""


@dataclass(frozen=True)
class AdminPage:
    """A page as it was answered; ``dialog`` is what it opens in its modal."""

    name: str
    html: str
    size: dict[str, int]
    dialog: str = ""


def _needed(path: Path) -> Path:
    if not path.exists():
        raise RuntimeError(f"{path} is missing: run `npm ci`.")
    return path


def built_stylesheet(folder: Path) -> Path:
    """The project's stylesheet as the image has it, built into *folder*."""
    built = folder / "styles.css"
    subprocess.run(
        [
            _needed(NODE_MODULES / ".bin" / "tailwindcss"),
            *("-i", settings.BASE_DIR / "tailwind" / "input.css"),
            *("-o", built),
        ],
        check=True,
        capture_output=True,
        cwd=settings.BASE_DIR,
        timeout=60,
    )
    return built


class _Answers:
    """What Chrome gets for an address: the page, a static file or nothing."""

    def __init__(self, stylesheet: Path) -> None:
        self.html = ""
        self._stylesheet = stylesheet
        self._files: dict[str, bytes | None] = {}

    def _file(self, name: str) -> bytes | None:
        if name not in self._files:
            found = (
                self._stylesheet if name == STYLESHEET else finders.find(name)
            )
            body = Path(found).read_bytes() if found else None
            if body and name.endswith(".css"):
                body = HOVER.sub(POINTED, body)
            self._files[name] = body
        return self._files[name]

    def __call__(self, route: Route) -> None:
        path = urlsplit(route.request.url).path
        if route.request.resource_type == "document" and path == "/":
            route.fulfill(
                body=self.html, content_type="text/html; charset=utf-8"
            )
            return
        name = path.removeprefix(settings.STATIC_URL)
        body = self._file(name) if name != path else None
        if body is None:
            route.fulfill(status=404)
            return
        kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
        route.fulfill(body=body, content_type=kind)


def _read(tab: Page, page: AdminPage) -> Iterator[str]:
    for theme in THEMES:
        tab.evaluate(SWITCH_THEME, theme)
        tab.evaluate(POINT, False)
        where = f"{page.name}, {theme}"
        for fault in [*tab.evaluate(AXE), *tab.evaluate(READING)]:
            yield f"{where}: {fault}"
        tab.evaluate(POINT, True)
        for fault in tab.evaluate(READING):
            yield f"{where}, pointed at: {fault}"


def _open(tab: Page, page: AdminPage) -> None:
    tab.set_viewport_size(page.size)
    tab.goto("http://admin.test/", wait_until="load")
    tab.add_style_tag(content=STILL)
    if page.dialog:
        tab.evaluate(
            """dialog => {
              document.querySelector('#modal-content').innerHTML = dialog
              Alpine.$data(document.body).openModal = true
            }""",
            page.dialog,
        )


def faults(pages: Iterable[AdminPage], stylesheet: Path) -> list[str]:
    """Every text and icon of *pages* that does not read, one line each."""
    axe = _needed(NODE_MODULES / "axe-core" / "axe.min.js").read_text("utf-8")
    answers = _Answers(stylesheet)
    found: list[str] = []
    with sync_playwright() as playwright:
        # The Chrome of the machine; GitHub's runners have one.
        browser = playwright.chromium.launch(channel="chrome")
        tab = browser.new_page()
        tab.route("**/*", answers)
        for page in pages:
            answers.html = page.html
            _open(tab, page)
            tab.evaluate(axe)
            found.extend(_read(tab, page))
        browser.close()
    return found
