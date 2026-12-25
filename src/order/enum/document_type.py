from django.db import models
from django.utils.translation import gettext_lazy as _


class OrderDocumentTypeEnum(models.TextChoices):
    RECEIPT = "RECEIPT", _("Receipt")
    INVOICE = "INVOICE", _("Invoice")

    PROFORMA = "PROFORMA", _("Proforma Invoice")
    SHIPPING_LABEL = "SHIPPING_LABEL", _("Shipping Label")
    RETURN_LABEL = "RETURN_LABEL", _("Return Label")
    CREDIT_NOTE = "CREDIT_NOTE", _("Credit Note")


class OrderCreateDocumentTypeEnum(models.TextChoices):
    RECEIPT = "RECEIPT", _("Receipt")
    INVOICE = "INVOICE", _("Invoice")
