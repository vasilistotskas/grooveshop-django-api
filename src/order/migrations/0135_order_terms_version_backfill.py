"""Fill ``Order.terms_version`` for the orders placed before it existed.

``0134`` added the field in the release before this one. The orders placed
until then, and those a pod of the release before it placed while that
release rolled out, hold their acceptance rows but no pointer. No writer
that leaves it empty is serving any more, so one pass covers them all, and
``order.confirmation_documents`` stops reading the rows for them.

The pointer is the order's terms row that is the best record those rows
give of its last placement: the one in the order's language
(``Order.language_code``, set with the acceptance at creation and at every
resume, so it is the language of the last placement), then the latest by
time and then id. A row is reused when the same text comes back, so an
order whose text in one language went from A to B and back to A points at
B: the rows cannot tell that case, and no other record of it exists. An
order whose language matches none of its rows (staff changed it) takes its
latest row. An order with no rows (placed before ``0092``, or created by
staff) keeps no pointer.
"""

from django.db import migrations
from django.db.models import Case, Exists, OuterRef, Subquery, When

# ``page_config.legal_documents.TERMS_SLUG``, as it was when this ran.
TERMS_SLUG = "terms"


def fill_terms_version(apps, schema_editor) -> None:
    Order = apps.get_model("order", "Order")
    OrderLegalAcceptance = apps.get_model("order", "OrderLegalAcceptance")
    terms_rows = OrderLegalAcceptance.objects.filter(
        order=OuterRef("pk"), document__page__slug=TERMS_SLUG
    )
    last_placement = (
        terms_rows
        # Annotated, then ordered by: an outer reference resolves in an
        # annotation, not in an ``order_by`` expression of a subquery.
        .annotate(
            other_language=Case(
                When(document__language_code=OuterRef("language_code"), then=0),
                default=1,
            )
        )
        .order_by("other_language", "-accepted_at", "-id")
        .values("document")[:1]
    )
    # Only the orders that have a terms row: the rest would be rewritten
    # from NULL to NULL, a row lock and a dead tuple each for nothing.
    Order._base_manager.filter(
        Exists(terms_rows), terms_version__isnull=True
    ).update(terms_version=Subquery(last_placement))


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0134_order_terms_version"),
    ]

    operations = [
        migrations.RunPython(fill_terms_version, migrations.RunPython.noop),
    ]
