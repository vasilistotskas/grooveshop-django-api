from django.db import models
from django.utils.translation import gettext_lazy as _


class CatalogueJobKind(models.TextChoices):
    EXPORT = "EXPORT", _("Export")
    IMPORT = "IMPORT", _("Import")
    UNDO = "UNDO", _("Undo of an import")


class CatalogueJobStatus(models.TextChoices):
    PENDING = "PENDING", _("Waiting to start")
    RUNNING = "RUNNING", _("In progress")
    READY = "READY", _("Ready")
    FAILED = "FAILED", _("Failed")
    EXPIRED = "EXPIRED", _("Expired")
    # An import's own: checked and waiting for a person, being written to the
    # products, written, and ended by hand on the way.
    REVIEW = "REVIEW", _("Waiting for your review")
    # Before the check can go on: the file does not say all that it needs.
    ASKING = "ASKING", _("Waiting for your answers")
    APPLYING = "APPLYING", _("Applying")
    DONE = "DONE", _("Applied")
    STOPPED = "STOPPED", _("Stopped")


class CatalogueFileFormat(models.TextChoices):
    XLSX = "XLSX", _("Excel (XLSX)")
    CSV = "CSV", _("CSV")


class CatalogueSource(models.TextChoices):
    """Another shop system whose own product export an import can read."""

    WOOCOMMERCE = "WOOCOMMERCE", "WooCommerce"
    SHOPIFY = "SHOPIFY", "Shopify"


class CatalogueJobError(models.TextChoices):
    """Why a job failed, as its page says it."""

    FAILED = "FAILED", _("Something went wrong while the file was written.")
    TIMED_OUT = "TIMED_OUT", _("The work stopped before it was finished.")
    REFUSED = "REFUSED", _("The file cannot be imported.")
    # An import's FAILED, which writes no file.
    UNEXPECTED = "UNEXPECTED", _("Something went wrong and the import ended.")


class CatalogueRowAction(models.TextChoices):
    """What a row of an uploaded file, or of an undo, would do."""

    CREATE = "CREATE", _("New product")
    UPDATE = "UPDATE", _("Changes")
    UNCHANGED = "UNCHANGED", _("No change")
    ERROR = "ERROR", _("Error")
    # A row of another shop system's file that is no product here.
    LEFT_OUT = "LEFT_OUT", _("Not imported")
    # An undo's alone: a product the import made.
    DELETE = "DELETE", _("Is removed")


class CatalogueRowState(models.TextChoices):
    """What became of a row that changes something."""

    WAITING = "WAITING", _("Not applied")
    APPLIED = "APPLIED", _("Applied")
    PARTLY = "PARTLY", _("Changed meanwhile")
    FAILED = "FAILED", _("Failed")


class CatalogueNameKind(models.TextChoices):
    """What a name of an uploaded file would create, in the order it is
    made: a value needs its attribute."""

    BRAND = "BRAND", _("Brand")
    TAG = "TAG", _("Tag")
    CATEGORY = "CATEGORY", _("Category")
    ATTRIBUTE = "ATTRIBUTE", _("Attribute")
    VALUE = "VALUE", _("Attribute Value")
    GROUP = "GROUP", _("Variant Group")


class CatalogueNameState(models.TextChoices):
    """What became of a name of the file."""

    WAITING = "WAITING", _("Not applied")
    CREATED = "CREATED", _("Created")
    CHANGED = "CHANGED", _("Changed")
    # Someone made it, or gave the title, before the import was applied.
    THERE = "THERE", _("There already")
    # Its parent went, or someone gave another title: left as it was.
    LEFT = "LEFT", _("Left as it was")
    # An undo's alone.
    REMOVED = "REMOVED", _("Removed")


class CataloguePictureState(models.TextChoices):
    """What became of a picture that a row names."""

    WAITING = "WAITING", _("Waiting")
    ADDED = "ADDED", _("Added")
    THERE = "THERE", _("There already")
    FAILED = "FAILED", _("Failed")
