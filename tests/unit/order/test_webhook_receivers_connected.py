"""The webhook receivers are connected by ``OrderConfig.ready()`` alone.

``order.webhooks.stripe`` is imported for its decorators, so a linter that
drops the "unused" import in ``ready()`` disconnects every Stripe receiver
without any other test noticing. A fresh interpreter that only runs
``django.setup()`` is the one place that shows it: importing the module in
the test process would connect them itself.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]

#: receiver -> the dj-stripe events it is registered for.
STRIPE_EVENT_RECEIVERS = {
    "handle_stripe_payment_succeeded": ["payment_intent.succeeded"],
    "handle_stripe_charge_fee": ["charge.succeeded", "charge.updated"],
    "handle_stripe_payment_failed": ["payment_intent.payment_failed"],
    "handle_stripe_payment_requires_action": ["payment_intent.requires_action"],
    "handle_stripe_charge_refunded": ["charge.refunded"],
    "handle_stripe_refund_made": ["refund.created", "refund.updated"],
    "handle_stripe_refund_failed": [
        "refund.failed",
        "refund.updated",
        "charge.refund.updated",
    ],
    "handle_stripe_dispute_created": ["charge.dispute.created"],
    "handle_stripe_dispute_closed": ["charge.dispute.closed"],
    "handle_stripe_checkout_completed": ["checkout.session.completed"],
    "handle_stripe_checkout_expired": ["checkout.session.expired"],
}

#: receiver -> the ``order.signals`` signal it listens to.
ORDER_SIGNAL_RECEIVERS = {
    "handle_stripe_payment_polled": "order_stripe_payment_polled",
    "handle_payment_without_order_found": "payment_without_order_found",
}

_PROBE = """
import json
import sys

import django

django.setup()

# ``ready()`` alone must have imported the receivers: read it before this
# script imports anything of its own.
assert "order.webhooks.stripe" in sys.modules, (
    "OrderConfig.ready() did not import order.webhooks.stripe"
)

from djstripe.models import Event
from djstripe.signals import WEBHOOK_SIGNALS

import order.signals as order_signals
import order.webhooks.stripe as stripe_receivers

events, signals = json.loads(sys.argv[1]), json.loads(sys.argv[2])
connected = {}
for name, event_names in events.items():
    function = getattr(stripe_receivers, name)
    connected[name] = all(
        function in WEBHOOK_SIGNALS[event]._live_receivers(Event)[0]
        for event in event_names
    )
for name, signal_name in signals.items():
    function = getattr(stripe_receivers, name)
    signal = getattr(order_signals, signal_name)
    connected[name] = function in signal._live_receivers(None)[0]
print("PROBE", json.dumps(connected))
"""


def _connected_after_setup() -> dict[str, bool]:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            _PROBE,
            json.dumps(STRIPE_EVENT_RECEIVERS),
            json.dumps(ORDER_SIGNAL_RECEIVERS),
        ],
        cwd=REPO_ROOT,
        env={
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "tests.settings",
            "PYTHONPATH": os.pathsep.join(
                [str(REPO_ROOT), str(REPO_ROOT / "src")]
            ),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    line = next(
        row for row in result.stdout.splitlines() if row.startswith("PROBE ")
    )
    return json.loads(line.removeprefix("PROBE "))


@pytest.fixture(scope="module")
def connected() -> dict[str, bool]:
    return _connected_after_setup()


@pytest.mark.parametrize(
    "name", [*STRIPE_EVENT_RECEIVERS, *ORDER_SIGNAL_RECEIVERS]
)
def test_the_receiver_is_connected_by_app_loading(connected, name):
    assert connected[name], f"{name} is not connected after django.setup()"
