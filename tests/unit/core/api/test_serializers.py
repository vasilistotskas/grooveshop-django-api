import decimal

from django.test import TestCase
from measurement.measures import Distance, Speed, Temperature, Weight
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from core.api.serializers import MeasurementSerializerField


class MeasurementSerializerFieldTest(TestCase):
    def setUp(self):
        self.weight_measurement_field = MeasurementSerializerField(
            measurement=Weight
        )
        self.distance_measurement_field = MeasurementSerializerField(
            measurement=Distance
        )
        self.temperature_measurement_field = MeasurementSerializerField(
            measurement=Temperature
        )

        self.weight = Weight(kg=10)
        self.distance = Distance(km=5)
        self.temperature = Temperature(c=25)

    def test_initialization(self):
        self.assertEqual(self.weight_measurement_field.measurement, Weight)
        self.assertEqual(self.distance_measurement_field.measurement, Distance)
        self.assertEqual(
            self.temperature_measurement_field.measurement, Temperature
        )

    def test_to_representation_with_measurement_object(self):
        result = self.weight_measurement_field.to_representation(self.weight)
        self.assertEqual(result, {"unit": "kg", "value": 10.0})

        result = self.distance_measurement_field.to_representation(
            self.distance
        )
        self.assertEqual(result, {"unit": "km", "value": 5.0})

        result = self.temperature_measurement_field.to_representation(
            self.temperature
        )
        self.assertEqual(result, {"unit": "c", "value": 25.0})

    def test_to_representation_with_decimal(self):
        result = self.weight_measurement_field.to_representation(
            decimal.Decimal("15.5")
        )
        self.assertEqual(result, {"unit": "g", "value": 15.5})

    def test_to_representation_with_float(self):
        result = self.distance_measurement_field.to_representation(7.5)
        self.assertEqual(result, {"unit": "m", "value": 7.5})

    def test_to_representation_with_int(self):
        result = self.temperature_measurement_field.to_representation(30)
        self.assertEqual(result, {"unit": "k", "value": 30.0})

    def test_to_representation_with_other_object(self):
        class CustomObject:
            def __str__(self):
                return "custom_value"

        obj = CustomObject()
        result = self.weight_measurement_field.to_representation(obj)
        self.assertEqual(result, {"unit": "unknown", "value": "custom_value"})

    def test_to_internal_value_with_valid_data(self):
        data = {"unit": "kg", "value": "10.5"}
        result = self.weight_measurement_field.to_internal_value(data)
        self.assertIsInstance(result, Weight)
        self.assertEqual(result.kg, 10.5)

        data = {"unit": "mi", "value": "3.1"}
        result = self.distance_measurement_field.to_internal_value(data)
        self.assertIsInstance(result, Distance)
        self.assertEqual(result.mi, 3.1)

        data = {"unit": "f", "value": "98.6"}
        result = self.temperature_measurement_field.to_internal_value(data)
        self.assertIsInstance(result, Temperature)
        self.assertEqual(result.f, 98.6)

    def _first_code(self, exc: serializers.ValidationError) -> str | None:
        detail = exc.detail
        assert isinstance(detail, list)
        first = detail[0]
        assert not isinstance(first, (list, dict))
        return first.code

    def test_to_internal_value_with_missing_keys(self):
        with self.assertRaises(serializers.ValidationError) as cm:
            self.weight_measurement_field.to_internal_value({"value": "10"})
        self.assertEqual(self._first_code(cm.exception), "missing_keys")

        with self.assertRaises(serializers.ValidationError) as cm:
            self.weight_measurement_field.to_internal_value({"unit": "kg"})
        self.assertEqual(self._first_code(cm.exception), "missing_keys")

        with self.assertRaises(serializers.ValidationError) as cm:
            self.weight_measurement_field.to_internal_value("not a dict")
        self.assertEqual(self._first_code(cm.exception), "missing_keys")

    def test_to_internal_value_with_invalid_unit(self):
        with self.assertRaises(serializers.ValidationError) as cm:
            self.weight_measurement_field.to_internal_value(
                {"unit": "invalid_unit", "value": "10"}
            )
        self.assertEqual(self._first_code(cm.exception), "invalid_unit")

    def test_to_internal_value_with_invalid_value(self):
        with self.assertRaises(serializers.ValidationError) as cm:
            self.weight_measurement_field.to_internal_value(
                {"unit": "kg", "value": "not a number"}
            )
        self.assertEqual(self._first_code(cm.exception), "invalid_value")

    def test_bidimensional_measure(self):
        speed_field = MeasurementSerializerField(measurement=Speed)

        speed = Speed(kph=100)
        result = speed_field.to_representation(speed)
        self.assertEqual(result, {"unit": "km__hr", "value": 100.0})

        data = {"unit": "mph", "value": "60"}
        result = speed_field.to_internal_value(data)
        self.assertIsInstance(result, Speed)
        self.assertAlmostEqual(result.mph, 60.0)

    def test_bidimensional_invalid_unit_is_a_validation_error(self):
        speed_field = MeasurementSerializerField(measurement=Speed)

        with self.assertRaises(ValidationError) as cm:
            speed_field.to_internal_value({"unit": "nope", "value": 1})
        self.assertEqual(self._first_code(cm.exception), "invalid_unit")

    def test_a_unit_that_is_not_one_is_a_validation_error(self):
        for measure, unit in (
            (Speed, "mi__hr__sec"),
            (Speed, "mi__"),
            (Speed, "__"),
            (Speed, "fps"),
            (Speed, "mps"),
            (Speed, ""),
            (Speed, None),
            (Speed, 5),
            (Speed, ["mph"]),
            (Weight, None),
            (Weight, 5),
            (Weight, ["kg"]),
            (Weight, {"kg": 1}),
        ):
            field = MeasurementSerializerField(measurement=measure)
            with (
                self.subTest(measure=measure.__name__, unit=unit),
                self.assertRaises(ValidationError) as cm,
            ):
                field.to_internal_value({"unit": unit, "value": 1})
            self.assertEqual(self._first_code(cm.exception), "invalid_unit")

    def test_every_alias_of_a_two_dimensional_measure_is_taken(self):
        field = MeasurementSerializerField(measurement=Speed)
        for alias, pair in Speed.ALIAS.items():
            with self.subTest(alias=alias):
                self.assertEqual(
                    field.to_internal_value({"unit": alias, "value": 60}),
                    field.to_internal_value({"unit": pair, "value": 60}),
                )

    def test_a_refusal_names_the_aliases_the_measure_has(self):
        field = MeasurementSerializerField(measurement=Speed)
        with self.assertRaises(ValidationError) as cm:
            field.to_internal_value({"unit": "fps", "value": 1})
        self.assertIn(
            "Valid units are: <unit>__<unit>, mph, kph.",
            str(cm.exception.detail[0]),
        )

    def test_a_value_that_is_no_number_is_a_validation_error(self):
        for value in (None, [], [1], {"a": 1}):
            with (
                self.subTest(value=value),
                self.assertRaises(ValidationError) as cm,
            ):
                self.weight_measurement_field.to_internal_value(
                    {"unit": "kg", "value": value}
                )
            self.assertEqual(self._first_code(cm.exception), "invalid_value")

    def test_integration_with_serializer(self):
        class SampleModel:
            def __init__(self, weight):
                self.weight = weight

        class SampleSerializer(serializers.Serializer):
            weight = MeasurementSerializerField(measurement=Weight)

        instance = SampleModel(weight=Weight(kg=20))
        serializer = SampleSerializer(instance)
        self.assertEqual(
            serializer.data["weight"], {"unit": "kg", "value": 20.0}
        )

        data = {"weight": {"unit": "lb", "value": "44.0924"}}
        serializer = SampleSerializer(data=data)
        self.assertTrue(serializer.is_valid())
        self.assertAlmostEqual(
            serializer.validated_data["weight"].kg, 20.0, places=1
        )
