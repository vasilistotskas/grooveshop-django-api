"""A stand-in for the mail provider, and the sender's runs against it."""

from __future__ import annotations

import json
from collections import Counter

import requests

from emails import optout
from emails.events import process
from emails.models import EmailLog, EmailSuppression
from newsletter import delivery

ADA, BOB, CY = (f"{name}@example.test" for name in ("ada", "bob", "cy"))
ALREADY = (409, "invalid_idempotent_request")


class Resend:
    """Resend's batch endpoint: it keeps a key with the first request it
    accepted under it, and an answer can be scripted for each call."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, list[dict]]] = []
        self.alone: list[dict] = []
        self.mailed: Counter[str] = Counter()
        self.keys: dict[str, str] = {}
        self.script: list = []
        self.invalid: set[str] = set()
        self.during = None

    def post(self, url, *, json, headers, timeout):
        if url == "https://api.resend.com/emails":
            self.alone.append(json)  # the store's own mail
            return answer(200, id="alone")
        assert url == "https://api.resend.com/emails/batch"
        key = headers["Idempotency-Key"]
        self.requests.append((key, json))
        if self.during:
            self.during()
        step = self.script.pop(0) if self.script else None
        if isinstance(step, tuple):
            return answer(*step)
        to = [message["to"][0] for message in json]
        if self.invalid & set(to):
            return answer(422, "validation_error")
        body = repr(json)
        if key in self.keys and self.keys[key] != body:
            return answer(*ALREADY)
        if key not in self.keys:
            self.keys[key] = body
            self.mailed.update(to)
        if step == "lost":
            raise requests.ReadTimeout("no answer")
        return answer(
            200, data=[{"id": f"{key}-{number}"} for number in range(len(to))]
        )

    def recipients(self) -> list[list[str]]:
        return [
            [message["to"][0] for message in messages]
            for _key, messages in self.requests
        ]


def answer(status: int, name: str = "", **body) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(
        {"name": name, **body} if name else body
    ).encode()
    return response


def run(campaign) -> str:
    """The run that is due next, at its time."""
    campaign.refresh_from_db()
    return delivery.run(campaign.pk, campaign.step)


def finish(campaign, clock, *, runs: int = 40) -> list[str]:
    """Every run until the campaign ends or stops, each at its time."""
    did = []
    for _number in range(runs):
        campaign.refresh_from_db()
        if campaign.status != "SENDING":
            return did
        clock.now = max(clock.now, campaign.next_batch_at)
        did.append(delivery.run(campaign.pk, campaign.step))
    raise AssertionError(f"Still being sent after {did}")


def state(campaign) -> tuple[str, str]:
    campaign.refresh_from_db()
    return campaign.status, campaign.pause_reason


def report(kind: str, address: str) -> None:
    """The provider's event about the campaign's mail to *address*."""
    log = EmailLog.objects.get(
        type_key="newsletter.campaign",
        recipient_hash=optout.address_hash(address),
    )
    process(
        f"evt-{log.uuid}",
        {
            "type": kind,
            "created_at": "2026-03-14T10:00:00.000Z",
            "data": {
                "email_id": "0a9a1a52-7c0f-4b55-9ac5-3f6f7a0c1d2e",
                "tags": {"schema": "acme", "log": str(log.uuid)},
                "bounce": {"type": "Permanent"},
            },
        },
        team=EmailSuppression.Team.OWN,
    )
