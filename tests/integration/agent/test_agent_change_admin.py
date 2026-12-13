"""The store admin's list of AI changes: every change an AI app made or
proposed, the filters per store user and AI app, and approving or
declining a proposal as the person who may make that change themselves.

The registry and its write scope are the tests' own
(``tests.utils.agent_actions``), patched where the admin and the apply
path look the registry up.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest
from allauth.idp.oidc.models import Client as OAuthClient
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from rest_framework import status

from agent.actions import proposals
from agent.actions.registry import Registry
from agent.admin import (
    AgentChangeAdmin,
    AgentClientFilter,
    StaffMemberFilter,
)
from agent.enum import ChangeState, Tier
from agent.models import AgentChange
from agent.staff import staff_mcp_resource
from product.factories.product import ProductFactory
from product.models.product import Product
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.enum import TenantMembershipRole
from tenant.models import TenantDomain
from tests.utils.agent_actions import (
    OWNER_ONLY_PERMISSION,
    SET_ALERT_LEVEL,
    SET_ALERT_LEVEL_LIVE,
    TEST_SCOPE,
    alert_level_now,
    declared,
    set_alert_level,
    with_test_scope,
)
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.staff_agent import issue_token
from tests.utils.store_settings import switch_store_settings

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

DIALOG = {"_form_submitted": "true"}
STORE_DOMAIN = "agent-change-admin.example"
AGENT_CLIENT_ID = "client-a"
START_LEVEL = 1
PROPOSED_LEVEL = 7
LATER_LEVEL = 3


@pytest.fixture(autouse=True)
def store() -> Iterator[object]:
    tenant = store_tenant("agent_change_admin")
    TenantDomain.objects.create(
        tenant=tenant, domain=STORE_DOMAIN, is_primary=True
    )
    previous = bind_store_tenant(tenant)
    # The store lets its team's AI apps in, or no proposal applies.
    switch_store_settings(STAFF_AI_ACCESS_ENABLED=True)
    yield tenant
    unbind_store_tenant(previous)


@pytest.fixture
def proposer(store):
    """The owner whose AI app made the proposals, still on the team and
    with the app still connected to this store."""
    owner = store_staff(store, TenantMembershipRole.OWNER)
    app = OAuthClient.objects.create(id=AGENT_CLIENT_ID, name="Claude")
    issue_token(
        app,
        owner,
        [TEST_SCOPE],
        resources=(staff_mcp_resource(STORE_DOMAIN),),
    )
    return owner


def _refused_by_the_store(data: dict[str, Any]) -> Product:
    """A service that refuses the change as a model's own check would."""
    raise DjangoValidationError("The level is above the shelf's capacity.")


def _conflicting_row(data: dict[str, Any]) -> Product:
    """A service whose write breaks a database constraint."""
    raise IntegrityError("duplicate key value violates unique constraint")


REFUSED_LIVE = declared(
    name="set_level_refused",
    tier=Tier.B,
    current_state=alert_level_now,
    run=lambda user, data: _refused_by_the_store(data),
)
CONFLICT_LIVE = declared(
    name="set_level_conflicting",
    tier=Tier.B,
    current_state=alert_level_now,
    run=lambda user, data: _conflicting_row(data),
)
GATED_LIVE = declared(
    name="set_level_when_newsletter",
    tier=Tier.B,
    current_state=alert_level_now,
    features=("newsletter",),
)
OWNER_ONLY_LIVE = declared(
    name="set_level_as_owner",
    tier=Tier.B,
    current_state=alert_level_now,
    permission=OWNER_ONLY_PERMISSION,
)


@pytest.fixture(autouse=True)
def registry() -> Iterator[Registry]:
    with with_test_scope():
        actions = Registry(
            [
                SET_ALERT_LEVEL,
                SET_ALERT_LEVEL_LIVE,
                OWNER_ONLY_LIVE,
                GATED_LIVE,
                REFUSED_LIVE,
                CONFLICT_LIVE,
            ]
        )
        with (
            mock.patch("agent.admin.REGISTRY", actions),
            mock.patch("agent.actions.proposals.REGISTRY", actions),
        ):
            yield actions


@pytest.fixture
def product() -> Product:
    return ProductFactory.create(
        low_stock_threshold=START_LEVEL, num_images=0, num_reviews=0
    )


def _signed_in(user) -> Client:
    client = Client()
    client.force_login(user, backend=PLATFORM_STAFF_BACKEND_PATH)
    return client


def _owner(store):
    return store_staff(store, TenantMembershipRole.OWNER)


def _proposal(product: Product, proposer, **fields) -> AgentChange:
    """A waiting proposal *proposer*'s AI app made, as ``propose`` records
    it."""
    data = {"product": product, "level": PROPOSED_LEVEL}
    return AgentChange.objects.create(
        **{
            "action": SET_ALERT_LEVEL_LIVE.name,
            "tier": Tier.B,
            "state": ChangeState.PROPOSED,
            "staff_id": proposer.pk,
            "agent_client": "Claude",
            "agent_client_id": AGENT_CLIENT_ID,
            "input": {"product": product.pk, "level": PROPOSED_LEVEL},
            "input_ids": {"product": product.pk},
            "expected_state": proposals.state_digest(
                SET_ALERT_LEVEL_LIVE, data
            ),
            "expires_at": timezone.now() + timedelta(minutes=30),
            **fields,
        }
    )


def _url(name: str, change: AgentChange) -> str:
    return reverse(f"admin:agent_agentchange_{name}", args=[change.pk])


def _listed(store, **query: str) -> list[object]:
    """The rows the list of AI changes shows for *query*."""
    response = _signed_in(_owner(store)).get(
        reverse("admin:agent_agentchange_changelist"), query
    )
    assert response.status_code == status.HTTP_200_OK
    return [change.pk for change in response.context["cl"].result_list]


def _filter(response, kind: type) -> Any:
    """The list's filter of *kind*."""
    return next(
        spec
        for spec in response.context["cl"].filter_specs
        if isinstance(spec, kind)
    )


def _decided_at(body: str) -> str:
    """What the page of a change shows as when it was decided."""
    label = body.index(">Decided at</label>")
    start = body.index('">', body.index("readonly", label)) + 2
    return body[start : body.index("</div>", start)].strip()


def _flash(response) -> list[str]:
    return [str(m) for m in get_messages(response.wsgi_request)]


#: What the page shows where the action names no current value.
_NOTHING_NOW = "—"


def _row(label: str, proposed: object, now: object) -> str:
    """One field of a proposal as its page shows it."""
    return f"<tr><th>{label}</th><td>{proposed}</td><td>{now}</td></tr>"


def _level(product: Product) -> int:
    product.refresh_from_db()
    return product.low_stock_threshold


class TestList:
    def test_it_lists_every_change_and_proposal(self, store, product, proposer):
        applied = AgentChange.objects.create(
            action=SET_ALERT_LEVEL.name,
            tier=Tier.A,
            state=ChangeState.APPLIED,
            staff_id=proposer.pk,
            agent_client="Claude",
            agent_client_id="client-a",
            target_type="product.Product",
            target_id=str(product.pk),
        )
        waiting = _proposal(product, proposer)

        response = _signed_in(_owner(store)).get(
            reverse("admin:agent_agentchange_changelist")
        )

        assert response.status_code == status.HTTP_200_OK
        rows = {c.pk for c in response.context["cl"].result_list}
        assert rows == {applied.pk, waiting.pk}

    def test_it_filters_by_store_user(self, store, product, proposer):
        owner = _owner(store)
        mine = _proposal(product, proposer, staff_id=owner.pk)
        _proposal(product, proposer, staff_id=owner.pk + 1)

        response = _signed_in(owner).get(
            reverse("admin:agent_agentchange_changelist"),
            {"staff": str(mine.staff_id)},
        )

        assert [c.pk for c in response.context["cl"].result_list] == [mine.pk]

    def test_the_store_user_choices_are_one_distinct_staff_id_each(
        self, store, product, proposer
    ):
        """The model's ordering is left out of the DISTINCT, or a person
        would be listed once per change."""
        _proposal(product, proposer)
        _proposal(product, proposer)

        with CaptureQueriesContext(connection) as queries:
            response = _signed_in(_owner(store)).get(
                reverse("admin:agent_agentchange_changelist")
            )

        distinct = [
            query["sql"]
            for query in queries.captured_queries
            if query["sql"].startswith("SELECT DISTINCT")
            and '"agent_agentchange"."staff_id"' in query["sql"]
        ]
        assert distinct == [
            (
                'SELECT DISTINCT "agent_agentchange"."staff_id" AS "staff_id" '
                'FROM "agent_agentchange"'
            )
        ]
        choices = _filter(response, StaffMemberFilter).lookup_choices
        assert [pk for pk, _label in choices] == [proposer.pk]

    def test_a_store_user_that_is_no_id_is_a_bad_lookup(
        self, store, product, proposer
    ):
        _proposal(product, proposer)

        response = _signed_in(_owner(store)).get(
            reverse("admin:agent_agentchange_changelist"), {"staff": "abc"}
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert response["Location"].endswith("?e=1")

    def test_it_filters_by_ai_app(self, store, product, proposer):
        claude = _proposal(product, proposer)
        _proposal(
            product,
            proposer,
            agent_client="ChatGPT",
            agent_client_id="client-b",
        )

        response = _signed_in(_owner(store)).get(
            reverse("admin:agent_agentchange_changelist"),
            {"agent_client": "client-a"},
        )

        assert [c.pk for c in response.context["cl"].result_list] == [claude.pk]

    def test_it_filters_by_state(self, store, product, proposer):
        _proposal(product, proposer)
        applied = _proposal(
            product,
            proposer,
            state=ChangeState.APPLIED,
            input=None,
        )

        assert _listed(store, state=ChangeState.APPLIED) == [applied.pk]

    def test_the_state_filter_agrees_with_the_state_shown(
        self, store, product, proposer
    ):
        """An overdue proposal reads expired before the sweep marks it, so
        it is listed under Expired and not under Proposed."""
        waiting = _proposal(product, proposer)
        overdue = _proposal(
            product, proposer, expires_at=timezone.now() - timedelta(seconds=1)
        )
        swept = _proposal(
            product, proposer, state=ChangeState.EXPIRED, input=None
        )

        assert _listed(store, state=ChangeState.PROPOSED) == [waiting.pk]
        assert sorted(
            _listed(store, state=ChangeState.EXPIRED), key=str
        ) == sorted([overdue.pk, swept.pk], key=str)

    def test_a_deleted_staff_account_can_still_be_chosen(
        self, store, product, proposer
    ):
        """Its changes stay in the list, so the person who made them stays
        in the filter, by their id."""
        gone_id = proposer.pk + 10_000
        theirs = _proposal(product, proposer, staff_id=gone_id)

        response = _signed_in(_owner(store)).get(
            reverse("admin:agent_agentchange_changelist")
        )

        choices = dict(_filter(response, StaffMemberFilter).lookup_choices)
        assert choices[gone_id] == f"Deleted staff account ({gone_id})"
        assert _listed(store, staff=str(gone_id)) == [theirs.pk]

    def test_an_ai_app_is_one_choice_whatever_it_was_named(
        self, store, product, proposer
    ):
        """An app that renamed itself is one client id, named as it was
        last; the id tells apart two apps that chose the same name."""
        older = _proposal(product, proposer, agent_client="Old name")
        AgentChange.objects.filter(pk=older.pk).update(
            created_at=timezone.now() - timedelta(days=1)
        )
        _proposal(product, proposer, agent_client="New name")

        response = _signed_in(_owner(store)).get(
            reverse("admin:agent_agentchange_changelist")
        )

        assert _filter(response, AgentClientFilter).lookup_choices == [
            (AGENT_CLIENT_ID, f"New name ({AGENT_CLIENT_ID})")
        ]

    def test_the_filters_offer_the_store_users_and_apps_seen(
        self, store, product, proposer
    ):
        owner = _owner(store)
        _proposal(product, proposer, staff_id=owner.pk)

        response = _signed_in(owner).get(
            reverse("admin:agent_agentchange_changelist")
        )

        titles = {
            str(spec.title) for spec in response.context["cl"].filter_specs
        }
        assert {"Store user", "AI app"} <= titles
        assert owner.email in response.content.decode() or (
            owner.get_full_name() in response.content.decode()
        )

    def test_a_proposal_shows_what_was_asked(self, store, product, proposer):
        waiting = _proposal(product, proposer)

        response = _signed_in(_owner(store)).get(_url("change", waiting))

        assert response.status_code == status.HTTP_200_OK
        body = response.content.decode()
        assert "Set a product&#x27;s low-stock alert level" in body
        assert _row("Level", PROPOSED_LEVEL, START_LEVEL) in body
        assert "Approve" in body
        assert "Decline" in body

    def test_a_related_object_is_named_not_numbered(
        self, store, product, proposer
    ):
        """The person reads which product, by its name, escaped like any
        text a store holds."""
        product.set_current_language("en")
        product.name = "<b>Vinyl</b> & co"
        product.save()
        waiting = _proposal(product, proposer)

        body = (
            _signed_in(_owner(store))
            .get(_url("change", waiting))
            .content.decode()
        )

        assert (
            _row(
                "Product",
                f"{escape(str(product))} ({product.pk})",
                _NOTHING_NOW,
            )
            in body
        )
        assert "<b>Vinyl</b>" not in body

    def test_what_an_overdue_proposal_asked_is_hidden(
        self, store, product, proposer
    ):
        """It can no longer be decided, so nobody reads it any more, swept
        or not."""
        overdue = _proposal(
            product, proposer, expires_at=timezone.now() - timedelta(seconds=1)
        )

        body = (
            _signed_in(_owner(store))
            .get(_url("change", overdue))
            .content.decode()
        )

        assert "<th>Level</th>" not in body
        assert "Proposed input" not in body

    def test_the_state_and_its_end_come_from_one_reading_of_the_clock(
        self, store, product, proposer
    ):
        """Read a microsecond before the expiry, then at it: the page shows
        a waiting proposal, not a waiting one that has already ended."""
        waiting = _proposal(product, proposer)
        readings = itertools.chain(
            [waiting.expires_at - timedelta(microseconds=1)],
            itertools.repeat(waiting.expires_at),
        )
        clock = SimpleNamespace(now=lambda: next(readings))
        client = _signed_in(_owner(store))

        with (
            mock.patch("agent.models.timezone", clock),
            mock.patch("agent.actions.proposals.timezone", clock),
        ):
            body = client.get(_url("change", waiting)).content.decode()

        assert ">Proposed</div>" in body
        assert _decided_at(body) == _NOTHING_NOW

    def test_input_that_no_longer_validates_is_shown_as_stored(
        self, store, product, proposer
    ):
        waiting = _proposal(
            product, proposer, input={"product": product.pk, "level": -5}
        )

        body = (
            _signed_in(_owner(store))
            .get(_url("change", waiting))
            .content.decode()
        )

        assert _row("Product", product.pk, _NOTHING_NOW) in body
        assert _row("Level", -5, _NOTHING_NOW) in body

    def test_what_was_asked_is_shown_only_to_who_may_make_the_change(
        self, store, product, proposer
    ):
        """An admin sees that the proposal exists, not the owner-only
        value it asks for."""
        waiting = _proposal(product, proposer, action=OWNER_ONLY_LIVE.name)

        as_admin = _signed_in(store_staff(store, TenantMembershipRole.ADMIN))
        as_owner = _signed_in(_owner(store))
        admin_page = as_admin.get(_url("change", waiting))
        owner_page = as_owner.get(_url("change", waiting))

        assert admin_page.status_code == status.HTTP_200_OK
        assert "<th>Level</th>" not in admin_page.content.decode()
        assert "<th>Level</th>" in owner_page.content.decode()

    def test_what_was_asked_is_hidden_when_its_action_is_gone(
        self, store, product, proposer
    ):
        """Nothing says who may read it, so nobody does."""
        waiting = _proposal(product, proposer)
        gone = Registry([])

        with mock.patch("agent.admin.REGISTRY", gone):
            page = _signed_in(_owner(store)).get(_url("change", waiting))

        assert page.status_code == status.HTTP_200_OK
        assert "<th>Level</th>" not in page.content.decode()

    def test_a_decided_change_offers_no_decision(
        self, store, product, proposer
    ):
        done = _proposal(
            product,
            proposer,
            state=ChangeState.DECLINED,
            input=None,
        )

        response = _signed_in(_owner(store)).get(_url("change", done))

        assert response.status_code == status.HTTP_200_OK
        assert _url("approve", done) not in response.content.decode()

    def test_nothing_can_be_added_or_deleted(self, store, product, proposer):
        waiting = _proposal(product, proposer)
        client = _signed_in(_owner(store))

        assert (
            client.get(reverse("admin:agent_agentchange_add")).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            client.post(_url("delete", waiting)).status_code
            == status.HTTP_403_FORBIDDEN
        )


class TestThePageNeverWrites:
    """A change is decided by its actions, which lock the row. The page of
    a change only shows it, so a form saved after (or while) an approval
    cannot write back what it was opened with."""

    def test_the_page_offers_no_save(self, store, product, proposer):
        waiting = _proposal(product, proposer)

        body = (
            _signed_in(_owner(store))
            .get(_url("change", waiting))
            .content.decode()
        )

        assert 'name="_save"' not in body
        assert 'name="_continue"' not in body

    def test_a_posted_form_is_refused_and_writes_nothing(
        self, store, product, proposer
    ):
        waiting = _proposal(product, proposer)

        response = _signed_in(_owner(store)).post(
            _url("change", waiting),
            {"state": ChangeState.APPLIED, "_save": "Save"},
        )

        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
        waiting.refresh_from_db()
        assert waiting.state == ChangeState.PROPOSED
        assert waiting.input is not None

    def test_a_save_after_an_approval_cannot_revert_it(
        self, store, product, proposer
    ):
        waiting = _proposal(product, proposer)
        client = _signed_in(_owner(store))
        client.get(_url("change", waiting))
        client.post(_url("approve", waiting), DIALOG)

        late_save = client.post(
            _url("change", waiting),
            {"state": ChangeState.PROPOSED, "input": "{}", "_save": "Save"},
        )

        assert late_save.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
        waiting.refresh_from_db()
        assert waiting.state == ChangeState.APPLIED
        assert waiting.input is None
        assert _level(product) == PROPOSED_LEVEL


class TestApprove:
    def test_it_makes_the_change_as_the_approver(
        self, store, product, proposer
    ):
        waiting = _proposal(product, proposer)
        approver = _owner(store)
        ran_as: list[int] = []

        def run(user, data):
            ran_as.append(user.pk)
            return set_alert_level(user, data)

        spied = replace(SET_ALERT_LEVEL_LIVE, run=run)
        with mock.patch(
            "agent.actions.proposals.REGISTRY", {spied.name: spied}
        ):
            response = _signed_in(approver).post(
                _url("approve", waiting), DIALOG
            )

        assert response.status_code == status.HTTP_200_OK
        assert ran_as == [approver.pk]
        assert _level(product) == PROPOSED_LEVEL
        waiting.refresh_from_db()
        assert waiting.state == ChangeState.APPLIED
        assert waiting.decided_by_id == approver.pk
        assert waiting.input is None
        assert waiting.target_id == str(product.pk)
        assert _flash(response) == ["The change was made."]

    def test_it_is_refused_when_the_value_changed_since(
        self, store, product, proposer
    ):
        waiting = _proposal(product, proposer)
        Product.objects.filter(pk=product.pk).update(
            low_stock_threshold=LATER_LEVEL
        )

        response = _signed_in(_owner(store)).post(
            _url("approve", waiting), DIALOG
        )

        assert _level(product) == LATER_LEVEL
        waiting.refresh_from_db()
        assert waiting.state == ChangeState.PROPOSED
        assert "changed since it was proposed" in _flash(response)[0]

    def test_an_overdue_proposal_cannot_be_approved(
        self, store, product, proposer
    ):
        """Past its time it is expired, swept or not: no decision is
        offered, and the apply path refuses it all the same."""
        waiting = _proposal(
            product, proposer, expires_at=timezone.now() - timedelta(seconds=1)
        )

        response = _signed_in(_owner(store)).post(
            _url("approve", waiting), DIALOG
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _level(product) == START_LEVEL

    def test_an_overdue_proposal_reads_expired_before_the_sweep(
        self, store, product, proposer
    ):
        waiting = _proposal(
            product, proposer, expires_at=timezone.now() - timedelta(seconds=1)
        )
        client = _signed_in(_owner(store))

        page = client.get(_url("change", waiting)).content.decode()
        listed = client.get(
            reverse("admin:agent_agentchange_changelist")
        ).content.decode()

        # The page shows its state as text, the list as a label.
        assert ">Expired</div>" in page
        assert ">Proposed</div>" not in page
        assert "Expired\n</span>" in listed
        assert "Proposed\n</span>" not in listed
        assert _url("approve", waiting) not in page
        assert _url("decline", waiting) not in page

    def test_a_decided_proposal_cannot_be_approved(
        self, store, product, proposer
    ):
        done = _proposal(
            product,
            proposer,
            state=ChangeState.DECLINED,
            input=None,
        )

        response = _signed_in(_owner(store)).post(_url("approve", done), DIALOG)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _level(product) == START_LEVEL

    def test_who_may_not_make_the_change_cannot_approve_it(
        self, store, product, proposer
    ):
        """Seeing and changing AI changes is not the action's permission:
        an admin does not hold the owner's."""
        waiting = _proposal(product, proposer, action=OWNER_ONLY_LIVE.name)
        admin = store_staff(store, TenantMembershipRole.ADMIN)

        response = _signed_in(admin).post(_url("approve", waiting), DIALOG)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _level(product) == START_LEVEL
        waiting.refresh_from_db()
        assert waiting.state == ChangeState.PROPOSED

    def test_the_owner_may_approve_what_an_admin_may_not(
        self, store, product, proposer
    ):
        waiting = _proposal(product, proposer, action=OWNER_ONLY_LIVE.name)

        response = _signed_in(_owner(store)).post(
            _url("approve", waiting), DIALOG
        )

        assert response.status_code == status.HTTP_200_OK
        waiting.refresh_from_db()
        assert waiting.state == ChangeState.APPLIED
        assert _level(product) == PROPOSED_LEVEL

    def test_the_apply_path_asks_again_whatever_the_page_offered(
        self, store, product, proposer
    ):
        """The page's offer is not trusted: the apply path checks the
        approver's permission again itself, inside the transaction that
        applies."""
        waiting = _proposal(product, proposer, action=OWNER_ONLY_LIVE.name)
        admin = store_staff(store, TenantMembershipRole.ADMIN)

        with mock.patch.object(
            AgentChangeAdmin, "has_approve_permission", return_value=True
        ):
            response = _signed_in(admin).post(_url("approve", waiting), DIALOG)

        assert _level(product) == START_LEVEL
        waiting.refresh_from_db()
        assert waiting.state == ChangeState.PROPOSED
        assert "does not allow this action" in _flash(response)[0]

    def test_a_store_feature_switched_off_since_stops_the_approval(
        self, store, product, proposer
    ):
        switch_store_settings(NEWSLETTER_ENABLED=False)
        waiting = _proposal(product, proposer, action=GATED_LIVE.name)

        response = _signed_in(_owner(store)).post(
            _url("approve", waiting), DIALOG
        )

        assert _level(product) == START_LEVEL
        waiting.refresh_from_db()
        assert waiting.state == ChangeState.PROPOSED
        assert _flash(response) == [
            (
                "The change was not made: The feature this change needs is "
                "switched off for this store."
            )
        ]

    def test_ai_changes_switched_off_since_stop_the_approval(
        self, store, product, proposer
    ):
        waiting = _proposal(product, proposer)
        switch_store_settings(STAFF_AI_ACCESS_ENABLED=False)

        response = _signed_in(_owner(store)).post(
            _url("approve", waiting), DIALOG
        )

        assert _level(product) == START_LEVEL
        waiting.refresh_from_db()
        assert waiting.state == ChangeState.PROPOSED
        assert _flash(response) == [
            (
                "The change was not made: AI changes are switched off for this "
                "store."
            )
        ]

    def test_a_check_of_the_store_refuses_it_with_its_reason(
        self, store, product, proposer
    ):
        waiting = _proposal(product, proposer, action=REFUSED_LIVE.name)

        response = _signed_in(_owner(store)).post(
            _url("approve", waiting), DIALOG
        )

        assert response.status_code == status.HTTP_200_OK
        waiting.refresh_from_db()
        assert waiting.state == ChangeState.PROPOSED
        assert _flash(response) == [
            (
                "The change was not made: The level is above the shelf's "
                "capacity."
            )
        ]

    def test_a_conflict_in_the_database_refuses_it(
        self, store, product, proposer
    ):
        waiting = _proposal(product, proposer, action=CONFLICT_LIVE.name)

        response = _signed_in(_owner(store)).post(
            _url("approve", waiting), DIALOG
        )

        assert response.status_code == status.HTTP_200_OK
        waiting.refresh_from_db()
        assert waiting.state == ChangeState.PROPOSED
        assert _flash(response) == [
            (
                "The change was not made: It conflicts with data the store "
                "already holds. Ask for it again."
            )
        ]
        assert "duplicate key" not in _flash(response)[0]

    def test_the_same_proposal_applies_while_the_feature_is_on(
        self, store, product, proposer
    ):
        switch_store_settings(NEWSLETTER_ENABLED=True)
        waiting = _proposal(product, proposer, action=GATED_LIVE.name)

        _signed_in(_owner(store)).post(_url("approve", waiting), DIALOG)

        assert _level(product) == PROPOSED_LEVEL

    def test_a_proposal_whose_action_is_gone_cannot_be_approved(
        self, store, product, proposer
    ):
        waiting = _proposal(product, proposer)
        with with_test_scope():
            gone = Registry([SET_ALERT_LEVEL])

        with (
            mock.patch("agent.admin.REGISTRY", gone),
            mock.patch("agent.actions.proposals.REGISTRY", gone),
        ):
            response = _signed_in(_owner(store)).post(
                _url("approve", waiting), DIALOG
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _level(product) == START_LEVEL

    def test_a_get_never_makes_the_change(self, store, product, proposer):
        waiting = _proposal(product, proposer)

        response = _signed_in(_owner(store)).get(_url("approve", waiting))

        assert _level(product) == START_LEVEL
        waiting.refresh_from_db()
        assert waiting.state == ChangeState.PROPOSED
        assert response.status_code == status.HTTP_200_OK


class TestDecline:
    def test_it_drops_the_proposal_and_changes_nothing(
        self, store, product, proposer
    ):
        waiting = _proposal(product, proposer)
        decider = _owner(store)

        response = _signed_in(decider).post(_url("decline", waiting), DIALOG)

        assert response.status_code == status.HTTP_200_OK
        assert _level(product) == START_LEVEL
        waiting.refresh_from_db()
        assert waiting.state == ChangeState.DECLINED
        assert waiting.input is None
        assert waiting.decided_by_id == decider.pk
        assert waiting.decided_at is not None
        assert _flash(response) == ["The change was declined."]

    def test_a_declined_proposal_is_never_applied_later(
        self, store, product, proposer
    ):
        waiting = _proposal(product, proposer)
        _signed_in(_owner(store)).post(_url("decline", waiting), DIALOG)

        response = _signed_in(_owner(store)).post(
            _url("approve", waiting), DIALOG
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _level(product) == START_LEVEL

    def test_it_can_clear_away_a_proposal_whose_action_is_gone(
        self, store, product, proposer
    ):
        waiting = _proposal(product, proposer)

        with with_test_scope():
            gone = Registry([SET_ALERT_LEVEL])
        with (
            mock.patch("agent.admin.REGISTRY", gone),
            mock.patch("agent.actions.proposals.REGISTRY", gone),
        ):
            response = _signed_in(_owner(store)).post(
                _url("decline", waiting), DIALOG
            )

        assert response.status_code == status.HTTP_200_OK
        waiting.refresh_from_db()
        assert waiting.state == ChangeState.DECLINED

    def test_who_may_not_make_the_change_cannot_decline_it(
        self, store, product, proposer
    ):
        """Seeing and changing AI changes is not the action's permission:
        an admin does not hold the owner's."""
        waiting = _proposal(product, proposer, action=OWNER_ONLY_LIVE.name)
        admin = store_staff(store, TenantMembershipRole.ADMIN)

        response = _signed_in(admin).post(_url("decline", waiting), DIALOG)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert _level(product) == START_LEVEL
        waiting.refresh_from_db()
        assert waiting.state == ChangeState.PROPOSED

    def test_the_owner_may_decline_what_an_admin_may_not(
        self, store, product, proposer
    ):
        waiting = _proposal(product, proposer, action=OWNER_ONLY_LIVE.name)

        response = _signed_in(_owner(store)).post(
            _url("decline", waiting), DIALOG
        )

        assert response.status_code == status.HTTP_200_OK
        waiting.refresh_from_db()
        assert waiting.state == ChangeState.DECLINED
        assert _level(product) == START_LEVEL
