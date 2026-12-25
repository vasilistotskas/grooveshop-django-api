"""Mark the time each product was off sale in its price record.

Until 0090 a spell did not say whether shoppers could open the product, so
the lowest price of the 30 days before a reduction could be one nobody was
offered. ``HistoricalProduct`` knows: it keeps ``active`` and ``is_deleted``
for a year, longer than the spells have existed for a product saved since.

* A spell during which the product went on or off sale is cut there, and each
  part says which it was. No price and no moment is lost: the parts cover the
  spell they came from.
* A reduction announced now by a product that was off sale at any time is
  replayed from its start through ``evaluate_reduction``, the function the
  live code uses, so an earlier price nobody was offered is not named any
  longer. The products it corrects are reindexed and their pages purged once
  the new release serves: ``product.tasks.sync_price_records`` waits in
  ``DeferredDispatch``, the queue in the database, which the sweep publishes.

What it cannot know: the time before a product's oldest history row (with
none left, its whole record), and a change made past ``save()``, which leaves
no row. The first takes the state that row, or the product today, has: a
price nobody may have been offered is not named. The second is dated now.

The products are locked, a batch at a time in pk order as every writer of
several takes them, until the migration commits, so a save of the release
still serving waits. One that had planned a new price before is then refused
by the one-current-spell constraint and rolls back. One that changes no price
writes back the announcement it had read: the few milliseconds between its
plan and its UPDATE are the one gap left.

The reverse is a no-op: 0090's reverse drops the column, and the parts are a
true record.
"""

from collections import defaultdict
from datetime import timedelta
from itertools import pairwise

from django.db import migrations
from django.utils import timezone

from product.pricing.evaluation import (
    PriceSpell,
    ReductionEpisode,
    evaluate_reduction,
)

BATCH = 500
HISTORY_DELETE = "-"
#: By then the pods and workers of the new release have replaced the old.
AFTER_THE_DEPLOY = timedelta(minutes=15)
#: One save dates its spell a moment before its history row.
SAME_SAVE = timedelta(seconds=5)


def _changes(rows, spells):
    """When being on sale changed: (from, on_sale), the first of them from
    the start of the record."""
    known = [(spells[0].valid_from, rows[0][1])]
    for at, on_sale in rows:
        if on_sale == known[-1][1]:
            continue
        began = [
            spell.valid_from
            for spell in spells
            if at - SAME_SAVE <= spell.valid_from <= at
        ]
        known.append((began[-1] if began else at, on_sale))
    return known


def _parts(spell, changes):
    """``spell`` cut wherever being on sale changed: (from, to, on_sale)."""
    inside = [
        at
        for at, _on in changes
        if at > spell.valid_from
        and (spell.valid_to is None or at < spell.valid_to)
    ]
    parts = []
    for start, end in pairwise([spell.valid_from, *inside, spell.valid_to]):
        # The last row at or before a moment holds the state then.
        on_sale = [on for at, on in changes if at <= start][-1]
        if parts and parts[-1][2] == on_sale:
            parts[-1] = (parts[-1][0], end, on_sale)
        else:
            parts.append((start, end, on_sale))
    return parts


def _replayed(spells, started_at, now):
    """The episode in force at ``now`` of a reduction that has run since
    ``started_at``."""
    episode = None
    for index, spell in enumerate(spells):
        if spell.valid_to is not None and spell.valid_to <= started_at:
            continue
        at = max(spell.valid_from, started_at)
        current = PriceSpell(spell.price, spell.valid_from, None, spell.on_sale)
        episode = evaluate_reduction(
            spells=[*spells[:index], current],
            is_reduction=True,
            episode=episode,
            now=at,
        )
    return evaluate_reduction(
        spells=spells, is_reduction=True, episode=episode, now=now
    )


def mark_off_sale(apps, schema_editor):
    Product = apps.get_model("product", "Product")
    Historical = apps.get_model("product", "HistoricalProduct")
    Spell = apps.get_model("product", "ProductPriceSpell")

    corrected = []
    product_ids = list(
        Product.objects.order_by("pk").values_list("pk", flat=True)
    )
    for start in range(0, len(product_ids), BATCH):
        chunk = product_ids[start : start + BATCH]
        products = {
            product.pk: product
            for product in Product.objects.select_for_update()
            .filter(pk__in=chunk)
            .order_by("pk")
            .only("active", "is_deleted", "prior_price", "reduction_started_at")
        }
        # Read once the locks are held: no history row of the batch is later.
        now = timezone.now()
        states = defaultdict(list)
        for pk, at, active, is_deleted in (
            Historical.objects.filter(id__in=chunk)
            .exclude(history_type=HISTORY_DELETE)
            .order_by("id", "history_date", "history_id")
            .values_list("id", "history_date", "active", "is_deleted")
        ):
            states[pk].append((at, active and not is_deleted))
        spells = defaultdict(list)
        for spell in Spell.objects.filter(product_id__in=chunk).order_by(
            "product_id", "valid_from", "id"
        ):
            spells[spell.product_id].append(spell)

        cut, added, repriced = [], [], []
        for pk, product in products.items():
            rows = [
                *states[pk],
                (now, product.active and not product.is_deleted),
            ]
            if not spells[pk] or all(on for _at, on in rows):
                continue
            changes = _changes(rows, spells[pk])
            record = []
            for spell in spells[pk]:
                parts = _parts(spell, changes)
                record += [PriceSpell(spell.price.amount, *p) for p in parts]
                _from, spell.valid_to, spell.on_sale = parts[0]
                cut.append(spell)
                added += [
                    Spell(
                        product_id=pk,
                        price=spell.price,
                        valid_from=valid_from,
                        valid_to=valid_to,
                        on_sale=on_sale,
                    )
                    for valid_from, valid_to, on_sale in parts[1:]
                ]
            if product.prior_price is None:
                continue
            verdict = _replayed(record, product.reduction_started_at, now)
            before = ReductionEpisode(
                product.reduction_started_at, product.prior_price
            )
            if verdict != before:
                product.prior_price = verdict.prior_price if verdict else None
                product.reduction_started_at = (
                    verdict.started_at if verdict else None
                )
                repriced.append(product)
        # The parts close their spell before the last one opens another: a
        # product has one current spell.
        Spell.objects.bulk_update(cut, ["valid_to", "on_sale"])
        Spell.objects.bulk_create(added)
        Product.objects.bulk_update(
            repriced, ["prior_price", "reduction_started_at"]
        )
        corrected += [product.pk for product in repriced]
    if corrected:
        schema_name = schema_editor.connection.schema_name
        apps.get_model("tenant", "DeferredDispatch").objects.create(
            task_name="product.tasks.sync_price_records",
            kwargs={"product_ids": corrected},
            headers={"_schema_name": schema_name},
            schema_name=schema_name,
            next_attempt_at=timezone.now() + AFTER_THE_DEPLOY,
        )


class Migration(migrations.Migration):
    dependencies = [
        ("product", "0090_price_spell_on_sale"),
        ("tenant", "0068_deferred_dispatch"),
    ]

    operations = [
        migrations.RunPython(
            mark_off_sale, reverse_code=migrations.RunPython.noop
        ),
    ]
