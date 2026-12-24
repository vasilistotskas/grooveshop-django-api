import factory

from devtools.factories import ModelFactory
from redirects.models import Redirect


class RedirectFactory(ModelFactory[Redirect]):
    from_path = factory.Sequence(lambda n: f"/old-{n}")
    to_path = factory.Sequence(lambda n: f"/new-{n}")

    class Meta:
        model = Redirect
