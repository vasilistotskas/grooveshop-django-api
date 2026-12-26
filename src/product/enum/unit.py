from django.db.models import TextChoices
from django.utils.translation import gettext_lazy as _


class ReferenceUnit(TextChoices):
    """The one unit a price per unit is shown for: those of Directive
    98/6/EC art. 2(b), and the wash and the piece of the Greek rules
    (decision 91354/2017, art. 2Δ par. 4)."""

    KILOGRAM = "kg", _("Kilogram (kg)")
    LITRE = "l", _("Litre (L)")
    METRE = "m", _("Metre (m)")
    SQUARE_METRE = "m2", _("Square metre (m²)")
    CUBIC_METRE = "m3", _("Cubic metre (m³)")
    WASH = "wash", _("Wash")
    PIECE = "piece", _("Piece")


class NetQuantityUnit(TextChoices):
    """The unit a pack states its contents in."""

    GRAM = "g", _("Gram (g)")
    KILOGRAM = "kg", _("Kilogram (kg)")
    MILLILITRE = "ml", _("Millilitre (ml)")
    LITRE = "l", _("Litre (L)")
    METRE = "m", _("Metre (m)")
    SQUARE_METRE = "m2", _("Square metre (m²)")
    CUBIC_METRE = "m3", _("Cubic metre (m³)")
    WASH = "wash", _("Wash")
    PIECE = "piece", _("Piece")
