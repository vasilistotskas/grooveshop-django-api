"""Finish a release once its pods serve, in one Django process.

The Argo CD PostSync hook of grooveshop-infrastructure runs it after every
resource of the sync is healthy, so this image is the one that serves and no
older pod is left. This is the one command its job runs
(``core.management.release_steps``); ``prepare_release`` is its other half,
before the pods roll.

The next deploy is judged from the first step's record, so that one is a
gate. What follows it brings up to date something the release serves without,
and never fails a deploy that is already live.
"""

from __future__ import annotations

from core.management.release_steps import ReleaseStepsCommand, Step


class Command(ReleaseStepsCommand):
    help = (
        "Run every step that follows a release once its pods serve: the "
        "record of its migrations, the page texts of the store search."
    )
    label = "after"
    stopped = (
        "The sync fails; the release serves. Record it before the next deploy."
    )
    steps = (
        Step("record_serving_migrations", "what the next deploy is judged by"),
        Step(
            "rebuild_page_text",
            "page texts read with an older block list",
            {"all_tenants": True, "stale": True},
            gate=False,
            advice=(
                "The search of the stores named above may miss what their "
                "pages say, until each one's next publish or manage.py "
                "rebuild_page_text --all-tenants"
            ),
        ),
    )
