"""The order emails: their types, their builders and their samples.

Each email about an order is an :class:`~emails.types.EmailType`, declared
in this package next to the code that reads the order for it
(``emails.EmailsConfig`` imports this package at boot and then freezes the catalogue). A type's
``build_context`` is the ONE reader of the order for that email: the
sending task (``emails.send.send_email``) and the admin preview
(``emails.preview``) both go through ``emails.render.render``,
so what the preview shows is what the order is sent. A change to what an
email says is made once.

Every builder runs under ``context.email_language(order, language)``: the
recipient's language is active, so every lazy label in the context
resolves in it, and the order's translated rows (pay way, country, region)
are switched to it whatever language they were loaded in. The subject is a
msgid with plain named fields, filled from the context by the pipeline
(``emails.render.format_subject``).

A carrier declares its own emails about a shipment in its app
(``shipping_acs.emails``, ``shipping_boxnow.emails``) through
:func:`order.emails.customer.shipment_email`, so this package names no
carrier.

What stays with the tasks (``order.tasks``, ``shipping_acs.tasks``,
``shipping_boxnow.tasks``): choosing WHEN to send (idempotency claims,
status gates) and the bookkeeping after a send.

Each type has a ``sample``: an unsaved object graph the preview renders
when no order is chosen. A sample carries its own lines and totals, so
nothing reads the database for it (``context.is_sample``).

The modules: ``context`` (what the builders share), ``customer`` (the
emails about an order and their types), ``ops`` (the staff's payment and
refund alerts) and ``previews`` (samples and ``preview_object``). Callers
import a name from its module, never from the package, which imports
``customer`` and ``ops`` for their registrations: in that order, the order
of the catalogue.
"""

from order.emails import customer, ops

__all__ = ("customer", "ops")
