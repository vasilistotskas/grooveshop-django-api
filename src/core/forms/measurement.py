import ast
from itertools import product

from django import forms
from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from measurement.base import BidimensionalMeasure, MeasureBase

# django-unfold is a hard dependency and the admin theme this project
# runs on, so there is no "without unfold" mode to fall back to. The
# guard only meant a real breakage would have rendered the plain Django
# widgets and left the admin looking subtly wrong with nothing logged.
from unfold.widgets import (
    UnfoldAdminSelectWidget,
    UnfoldAdminTextInputWidget,
)

from core.forms.numbers import TypedFloatField
from core.measurement import get_measurement


class MeasurementWidget(forms.MultiWidget):
    # As every composite box of the admin (``BaseModelAdmin``).
    use_fieldset = False

    def __init__(
        self,
        attrs=None,
        float_widget=None,
        unit_choices_widget=None,
        unit_choices=None,
        *args,
        **kwargs,
    ):
        self.unit_choices = unit_choices

        if not float_widget:
            float_widget = UnfoldAdminTextInputWidget(attrs=attrs)

        if not unit_choices_widget:
            unit_choices_widget = UnfoldAdminSelectWidget(
                attrs=attrs, choices=unit_choices
            )

        widgets = (float_widget, unit_choices_widget)
        super().__init__(widgets, attrs)

    def decompress(self, value):
        # A measure of zero is falsy, and is a value all the same: a weight
        # nobody filled in is stored as 0, and an empty box for it made a
        # required field refuse every save of that product.
        if isinstance(value, MeasureBase) or value:
            if isinstance(value, str):
                try:
                    literal_value = ast.literal_eval(value)
                    magnitude, unit = literal_value
                except ValueError, SyntaxError:
                    literal_value = value
                    magnitude, unit = [
                        v.strip() for v in literal_value.split(" ")
                    ]
                return [float(magnitude), unit]
            elif isinstance(value, MeasureBase):
                choice_units = {u for u, n in self.unit_choices}
                unit = value.STANDARD_UNIT
                if unit not in choice_units:
                    unit = choice_units.pop()

                magnitude = getattr(value, unit)
                return [magnitude, unit]

        return [None, None]


class MeasurementFormField(forms.MultiValueField):
    def __init__(
        self,
        measurement,
        max_value=None,
        min_value=None,
        unit_choices=None,
        validators=None,
        bidimensional_separator=settings.MEASUREMENT_BIDIMENSIONAL_SEPARATOR,
        *args,
        **kwargs,
    ):
        if not issubclass(measurement, MeasureBase | BidimensionalMeasure):
            raise TypeError(f"{measurement} must be a subclass of MeasureBase")

        self.measurement = measurement
        if not unit_choices:
            if issubclass(measurement, BidimensionalMeasure):
                assert isinstance(bidimensional_separator, str), (
                    f"Supplied bidimensional_separator for {measurement} must be of string/unicode type;"
                    f" Instead got type {type(bidimensional_separator)!s}"
                )
                unit_choices = tuple(
                    (
                        (
                            f"{primary}__{reference}",
                            "{}{}{}".format(
                                getattr(
                                    measurement.PRIMARY_DIMENSION, "LABELS", {}
                                ).get(primary, primary),
                                bidimensional_separator,
                                getattr(
                                    measurement.REFERENCE_DIMENSION,
                                    "LABELS",
                                    {},
                                ).get(reference, reference),
                            ),
                        )
                        for primary, reference in product(
                            measurement.PRIMARY_DIMENSION.get_units(),
                            measurement.REFERENCE_DIMENSION.get_units(),
                        )
                    )
                )
            else:
                unit_choices = tuple(
                    (u, getattr(measurement, "LABELS", {}).get(u, u))
                    for u in measurement.get_units()
                )

        if validators is None:
            validators = []

        if min_value is not None:
            if not isinstance(min_value, MeasureBase):
                msg = f'"min_value" must be a measure, got {type(min_value)}'
                raise ValueError(msg)
            validators += [MinValueValidator(min_value)]

        if max_value is not None:
            if not isinstance(max_value, MeasureBase):
                msg = f'"max_value" must be a measure, got {type(max_value)}'
                raise ValueError(msg)
            validators += [MaxValueValidator(max_value)]

        float_field = TypedFloatField(*args, **kwargs)
        choice_field = forms.ChoiceField(choices=unit_choices)

        widget = MeasurementWidget(
            float_widget=float_field.widget,
            unit_choices_widget=choice_field.widget,
            unit_choices=unit_choices,
        )

        fields = (float_field, choice_field)

        kwargs["widget"] = widget
        kwargs["validators"] = validators

        super().__init__(fields, **kwargs)

    def get_bound_field(self, form, field_name):
        # The number's own field is never on a form, so what its half of the
        # box showed is told to it here.
        bound = super().get_bound_field(form, field_name)
        number, _unit = self.widget.decompress(bound.initial)
        number_field = self.fields[0]
        assert isinstance(number_field, TypedFloatField)
        number_field.remember(number)
        return bound

    def compress(self, data_list):
        if not data_list:
            return None

        value, unit = data_list
        if value in self.empty_values:
            return None

        return get_measurement(self.measurement, value, unit)
