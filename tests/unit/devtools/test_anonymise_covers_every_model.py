"""Every model has a decided outcome in the staging anonymiser.

The refresh copies production into staging, so a model nobody thought
about is a model whose customers' data reaches staging unchanged. Same
shape as ``tests/unit/user/test_erasure_covers_every_user_relation.py``,
and for the same reason: forgetting is silent.

Six questions, each with its own failure message:

* is every model scrubbed, deleted or named as holding nothing personal?
* does every field that LOOKS personal (an e-mail, a phone, an IP, a
  name-shaped column) have a rule, or a stated reason to be kept?
* does every text, list, file and UUID column of a model that holds personal
  data have a rule, or a stated reason to be kept, whatever it is called?
* is every part of a JSON column that erasure clears removed here too?
* is every store setting that names the store known to the scan?
* does everything GDPR erasure handles also get handled here?

None of them sees a new KEY in a JSON column: whoever adds one that no key
rule and no shape marks as personal names it in the model's
``PERSONAL_METADATA``. ``scan.py`` is the runtime backstop for what none of these can see; these
tests are what makes a new model a CI failure instead of a refresh-time
surprise.
"""

from __future__ import annotations

import pytest
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.postgres.fields import ArrayField
from django.db import models
from phonenumber_field.modelfields import PhoneNumberField

from devtools.anonymise import exemptions, rules
from tests.unit.user.test_erasure_covers_every_user_relation import (
    _handled_model_names,
)

User = get_user_model()

_PERSONAL_TYPES = (
    models.EmailField,
    PhoneNumberField,
    models.GenericIPAddressField,
)
# Name-shaped columns the field TYPE does not reveal.
_PERSONAL_NAMES = frozenset(
    {
        "first_name",
        "last_name",
        "full_name",
        "email",
        "phone",
        "ip_address",
        "user_agent",
        "street",
        "street_number",
        "address",
        "city",
        "zipcode",
        "postal_code",
        "birth_date",
        "session_key",
        "session_id",
        "recipient_name",
        "sender_name",
        "company_name",
        "vat_id",
        "bio",
        # Free text a member of staff typed about a refund or a return.
        "reason",
    }
)


def _is_personal_looking(field: models.Field) -> bool:
    return isinstance(field, _PERSONAL_TYPES) or field.name in _PERSONAL_NAMES


def test_every_model_is_scrubbed_deleted_or_declared_not_personal():
    undecided = sorted(
        model._meta.label
        for model in apps.get_models()
        if rules.resolve(model) is None
    )

    assert not undecided, (
        "These models have no staging-anonymisation decision. Add a "
        "`Scrub` or `Delete` to `devtools.anonymise.rules.REGISTRY`, or "
        "list the model in `NOT_PERSONAL` with the reason it holds nothing "
        "about a person:\n  " + "\n  ".join(undecided)
    )


def test_no_decision_names_a_model_that_is_gone_or_is_made_twice():
    labels = {model._meta.label for model in apps.get_models()}
    stale = sorted(
        (set(rules.REGISTRY) | set(exemptions.NOT_PERSONAL)) - labels
    )
    twice = sorted(set(rules.REGISTRY) & set(exemptions.NOT_PERSONAL))
    wipe_apps = {model._meta.app_label for model in apps.get_models()}
    wipe_names = {
        f"{app}.{name}"
        for app, names in rules.WIPE_APPS.items()
        for name in names
    }

    assert not stale, f"These models no longer exist: {stale}"
    assert not twice, f"Decided twice (rule AND not-personal): {twice}"
    assert set(rules.WIPE_APPS) <= wipe_apps
    assert wipe_names <= labels, (
        f"Unknown wipe exceptions: {wipe_names - labels}"
    )


@pytest.mark.parametrize(
    ("label", "rule"),
    sorted(
        (label, rule)
        for label, rule in rules.REGISTRY.items()
        if isinstance(rule, rules.Scrub)
    ),
)
def test_a_scrub_names_real_fields_and_links(label, rule):
    model = apps.get_model(label)
    fields = {f.name: f for f in model._meta.concrete_fields}

    assert set(rule.fields) <= set(fields), (
        f"{label}: no such field(s) {set(rule.fields) - set(fields)}"
    )
    if rule.user_fk:
        assert fields[rule.user_fk].related_model is User
    if rule.order_fk:
        assert fields[rule.order_fk].related_model._meta.label == "order.Order"


def test_every_personal_looking_field_is_scrubbed_or_explained():
    undecided = []
    for model in apps.get_models():
        rule = rules.resolve(model)
        if isinstance(rule, rules.Delete):
            continue
        scrubbed = (
            rule.handled_fields() if isinstance(rule, rules.Scrub) else set()
        )
        for field in model._meta.concrete_fields:
            label = f"{model._meta.label}.{field.name}"
            if (
                _is_personal_looking(field)
                and field.name not in scrubbed
                and label not in exemptions.NOT_PERSONAL_FIELDS
            ):
                undecided.append(label)

    assert not undecided, (
        "These fields look personal but are neither scrubbed nor named in "
        "`exemptions.NOT_PERSONAL_FIELDS` with a reason:\n  "
        + "\n  ".join(sorted(undecided))
    )


#: The control plane's own rows: a tenant is a store, its other columns are
#: the store's configuration, and its credentials are derived, not listed.
_STORE_MODELS = frozenset({"tenant.Tenant", "tenant.HistoricalTenant"})


def _can_name_or_open(field: models.Field) -> bool:
    """A column any text can end up in, or a UUID, which can be a bearer."""
    return (
        isinstance(
            field,
            models.CharField
            | models.TextField
            | models.JSONField
            | ArrayField
            | models.FileField
            | models.UUIDField,
        )
        and not field.choices
        and not field.name.endswith("_currency")
        and field.name != "language_code"
    )


def test_every_column_beside_personal_data_is_decided():
    """Not only the columns whose name looks personal.

    A payout's ``customer_ref_no_2`` and an order's ``payment_id`` carry the
    order's bearer UUID: nothing in the name says so, and the refresh was the
    first to find out.
    """
    undecided = []
    for model in apps.get_models():
        rule = rules.resolve(model)
        label = model._meta.label
        if not isinstance(rule, rules.Scrub) or label in _STORE_MODELS:
            continue
        undecided.extend(
            f"{label}.{field.name}"
            for field in model._meta.concrete_fields
            if _can_name_or_open(field)
            and field.name not in rule.handled_fields()
            and f"{label}.{field.name}" not in exemptions.KEPT_COLUMNS
            and f"{label}.{field.name}" not in exemptions.NOT_PERSONAL_FIELDS
        )

    assert not undecided, (
        "These columns belong to a model that holds personal data. Give each "
        "a `Kind` in its `Scrub` (`REFERENCE` if it can carry an order, cart "
        "or gift-card id, `UUID` if whoever holds it can open the record), or "
        "name it in `exemptions.KEPT_COLUMNS` with the reason it holds nothing "
        "personal:\n  " + "\n  ".join(sorted(undecided))
    )


def test_what_erasure_clears_inside_a_json_column_is_removed():
    """``PERSONAL_METADATA`` names the paths erasure clears of ``metadata``:
    a typed reason, a click id, which no key or shape marks as personal."""
    rewritten = {}
    for model in apps.get_models():
        if "PERSONAL_METADATA" not in vars(model):
            continue
        rule = rules.resolve(model)
        assert isinstance(rule, rules.Scrub), model._meta.label
        rewritten[model._meta.label] = rule.fields["metadata"]

    assert rewritten == dict.fromkeys(
        (
            "order.Order",
            "shipping_acs.AcsShipment",
            "shipping_boxnow.BoxNowShipment",
        ),
        rules.F(rules.Kind.JSON, drop_personal=True),
    )


def test_a_kept_account_keeps_only_what_is_decided():
    """An order placed with a shared demo login is a real visitor's."""
    scrubs = {
        label: rule
        for label, rule in rules.REGISTRY.items()
        if isinstance(rule, rules.Scrub)
    }

    assert {k for k, rule in scrubs.items() if rule.kept_for_operator} == {
        "user.UserAccount",
        "account.EmailAddress",
        "core.CachePurgeLog",
    }
    assert {
        k: rule.kept_for_demo
        for k, rule in scrubs.items()
        if rule.kept_for_demo
    } == {
        "user.UserAccount": ("email", "password"),
        "account.EmailAddress": ("email",),
    }


def test_no_column_is_both_scrubbed_and_kept():
    both = sorted(
        f"{label}.{name}"
        for label, rule in rules.REGISTRY.items()
        if isinstance(rule, rules.Scrub)
        for name in rule.handled_fields()
        if f"{label}.{name}"
        in {**exemptions.KEPT_COLUMNS, **exemptions.NOT_PERSONAL_FIELDS}
    )

    assert not both, f"Scrubbed AND declared kept: {both}"


def test_every_setting_that_names_the_store_is_known_to_the_scan():
    """The store's owner can be its customer under the same name or address,
    and then a setting that prints it would read as a leak."""
    declared = {s["name"]: s["type"] for s in settings.EXTRA_SETTINGS_DEFAULTS}
    names_the_store = {
        name
        for name, kind in declared.items()
        if kind in ("string", "text", "email", "json")
        and name.endswith(
            ("EMAIL", "PHONE", "NAME", "TITLE", "CONTACT", "OFFICES")
        )
    }

    assert names_the_store == set(exemptions.STORE_IDENTITY_SETTINGS)


def test_no_field_exemption_outlives_its_field():
    live = {
        f"{model._meta.label}.{field.name}"
        for model in apps.get_models()
        for field in model._meta.concrete_fields
    }
    stale = sorted(
        (set(exemptions.NOT_PERSONAL_FIELDS) | set(exemptions.KEPT_COLUMNS))
        - live
    )

    assert not stale, f"These fields are gone; drop their exemptions: {stale}"


@pytest.mark.parametrize(
    ("label", "reason"),
    sorted(
        {
            **exemptions.NOT_PERSONAL,
            **exemptions.NOT_PERSONAL_FIELDS,
            **exemptions.KEPT_COLUMNS,
        }.items()
    ),
)
def test_every_exemption_states_a_reason(label, reason):
    assert len(reason) > 20, f"{label} needs a real reason, not '{reason}'"


def test_everything_gdpr_erasure_handles_is_not_exempt_here():
    """A model erasure treats as personal cannot be "not personal" here."""
    handled = _handled_model_names()
    assert handled, "Parsed no querysets: the detector is broken."

    exempt = sorted(
        model._meta.label
        for model in apps.get_models()
        if model.__name__ in handled and isinstance(rules.resolve(model), str)
    )

    assert not exempt, (
        "GDPR erasure handles these models but the staging anonymiser "
        f"declares them not personal: {exempt}"
    )
