import factory

from redirects.models import Redirect


class RedirectFactory(factory.django.DjangoModelFactory):
    from_path = factory.Sequence(lambda n: f"/old-{n}")
    to_path = factory.Sequence(lambda n: f"/new-{n}")

    class Meta:
        model = Redirect
