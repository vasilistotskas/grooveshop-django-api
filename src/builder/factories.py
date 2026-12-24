import factory
from django.utils import timezone

from builder.models import (
    BuilderDocument,
    BuilderReference,
    BuilderRelease,
    BuilderScheduledPublish,
    BuilderVersion,
    DocumentKind,
    MediaAsset,
    ReferenceKind,
)
from devtools.factories import ModelFactory


class BuilderDocumentFactory(ModelFactory[BuilderDocument]):
    kind = DocumentKind.PAGE
    key = factory.Sequence(lambda n: f"page:page-{n}")

    class Meta:
        model = BuilderDocument


class BuilderVersionFactory(ModelFactory[BuilderVersion]):
    document = factory.SubFactory(BuilderDocumentFactory)
    number = 1
    data = factory.LazyFunction(lambda: {"sections": {}, "order": []})
    catalogue_hash = "hash"
    content_hash = factory.Sequence(lambda n: f"{n:064x}")
    size_bytes = 32

    class Meta:
        model = BuilderVersion


class BuilderReleaseFactory(ModelFactory[BuilderRelease]):
    number = factory.Sequence(lambda n: n + 1)
    versions = factory.LazyFunction(dict)

    class Meta:
        model = BuilderRelease


class BuilderReferenceFactory(ModelFactory[BuilderReference]):
    kind = ReferenceKind.PRODUCT
    target = factory.Sequence(str)
    document = "template:home"
    node_path = "/sections/hero/settings/productId"

    class Meta:
        model = BuilderReference


class BuilderScheduledPublishFactory(ModelFactory[BuilderScheduledPublish]):
    scheduled_for = factory.LazyFunction(timezone.now)
    versions = factory.LazyFunction(dict)
    revisions = factory.LazyFunction(dict)

    class Meta:
        model = BuilderScheduledPublish


class MediaAssetFactory(ModelFactory[MediaAsset]):
    """A media library picture, its file named but not stored: the alt text
    is translated and left empty."""

    file = factory.Sequence(lambda n: f"builder/media/asset-{n}.png")
    width = 40
    height = 20
    mime = "image/png"
    size_bytes = 100

    class Meta:
        model = MediaAsset
