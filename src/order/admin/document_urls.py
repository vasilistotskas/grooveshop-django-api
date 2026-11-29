from django.urls import reverse

from order.models.invoice import Invoice
from order.models.retail_credit import RetailCredit


def _invoice_download_url(invoice: Invoice) -> str | None:
    """Admin-only URL to stream the stored PDF back through admin auth."""
    if not invoice.pk:
        return None
    return reverse("admin:order_invoice_download", args=[invoice.pk])


def _credit_download_url(credit: RetailCredit) -> str | None:
    """Admin-only URL to stream a credit document's PDF."""
    if not credit.pk:
        return None
    return reverse("admin:order_credit_download", args=[credit.pk])
