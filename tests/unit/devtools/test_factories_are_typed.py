"""Every model factory names the model it builds as its type argument.

``ty`` reads what a factory returns from that argument, so a factory without
it turns its results back into the factory itself.
"""

import importlib
import importlib.util
import inspect
import pkgutil
from typing import get_args, get_origin

import factory
import pytest
from django.apps import apps
from django.conf import settings
from parler.models import TranslatedFieldsModel

from devtools.factories import CustomDjangoModelFactory, ModelFactory


def _factory_modules():
    for config in apps.get_app_configs():
        if not config.path.startswith(str(settings.SRC_DIR)):
            continue
        name = f"{config.name}.factories"
        if importlib.util.find_spec(name) is None:
            continue
        module = importlib.import_module(name)
        yield module
        for info in pkgutil.iter_modules(getattr(module, "__path__", [])):
            yield importlib.import_module(f"{name}.{info.name}")


FACTORIES = sorted(
    {
        obj
        for module in _factory_modules()
        for _, obj in inspect.getmembers(module, inspect.isclass)
        if issubclass(obj, factory.django.DjangoModelFactory)
        and obj._meta.model is not None
    },
    key=lambda obj: f"{obj.__module__}.{obj.__name__}",
)


def _declared_model(factory_class):
    for klass in factory_class.__mro__:
        for base in klass.__dict__.get("__orig_bases__", ()):
            if get_origin(base) in (ModelFactory, CustomDjangoModelFactory):
                (argument,) = get_args(base)
                if isinstance(argument, type):
                    return argument
    return None


def test_the_factories_are_found():
    assert "ProductFactory" in {obj.__name__ for obj in FACTORIES}


@pytest.mark.parametrize(
    "factory_class", FACTORIES, ids=lambda obj: obj.__name__
)
def test_a_factory_declares_the_model_it_builds(factory_class):
    declared = _declared_model(factory_class)
    model = factory_class._meta.model

    # A model declared through ``TranslatedFields(...)`` has no class ``ty``
    # can name: its factory names the base parler builds it from.
    if declared is TranslatedFieldsModel:
        assert issubclass(model, TranslatedFieldsModel)
    else:
        assert declared is model
