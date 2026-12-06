"""Unit tests for ``builder.brand_guide`` validation and normalisation."""

from __future__ import annotations

import pytest
from rest_framework.exceptions import ValidationError

from builder.brand_guide import (
    MAX_ABOUT_LENGTH,
    MAX_AVOID_LENGTH,
    MAX_EXAMPLE_LENGTH,
    MAX_EXAMPLES,
    MAX_NEVER_TRANSLATE,
    MAX_NEVER_TRANSLATE_LENGTH,
    MAX_TONE_LENGTH,
    validate_guide,
)


def _valid_payload(**overrides):
    base = {
        "form_of_address": "formal",
        "never_translate": ["GrooveShop"],
        "languages": {
            "el": {
                "about": "Ηλεκτρονικό κατάστημα.",
                "tone": "Φιλικό και επαγγελματικό.",
                "avoid": "Υπερβολές.",
                "examples": ["Καλώς ήρθατε στο κατάστημά μας."],
            },
            "en": {
                "about": "Online store.",
                "tone": "Friendly and professional.",
                "avoid": "Hype.",
                "examples": ["Welcome to our store."],
            },
        },
    }
    base.update(overrides)
    return base


def _codes(exc: ValidationError) -> set[str]:
    found: set[str] = set()

    def walk(node):
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif hasattr(node, "code"):
            found.add(node.code)

    walk(exc.detail)
    return found


class TestValidation:
    def test_normalises_strings_and_drops_empty_examples(self):
        raw = {
            "form_of_address": "informal",
            "never_translate": ["  GrooveShop\r\n", "\rAudioPro  "],
            "languages": {
                "el": {
                    "about": "  Γραμμή 1\r\nΓραμμή 2\rΓραμμή 3  ",
                    "tone": "  Ζεστό\r\nύφος  ",
                    "avoid": "  Όχι\r\nκλισέ  ",
                    "examples": [
                        "  Πρώτο\r\nπαράδειγμα  ",
                        "   ",
                        "\r\n",
                        "  Δεύτερο  ",
                    ],
                },
            },
        }

        cleaned = validate_guide(raw, served_locales=["el"])

        assert cleaned == {
            "form_of_address": "informal",
            "never_translate": ["GrooveShop", "AudioPro"],
            "languages": {
                "el": {
                    "about": "Γραμμή 1\nΓραμμή 2\nΓραμμή 3",
                    "tone": "Ζεστό\nύφος",
                    "avoid": "Όχι\nκλισέ",
                    "examples": ["Πρώτο\nπαράδειγμα", "Δεύτερο"],
                },
            },
        }

    def test_caps_at_exact_boundary_pass(self):
        payload = {
            "form_of_address": "formal",
            "never_translate": [
                f"term-{i:03d}-" + "x" * (MAX_NEVER_TRANSLATE_LENGTH - 9)
                for i in range(MAX_NEVER_TRANSLATE)
            ],
            "languages": {
                "el": {
                    "about": "α" * MAX_ABOUT_LENGTH,
                    "tone": "β" * MAX_TONE_LENGTH,
                    "avoid": "γ" * MAX_AVOID_LENGTH,
                    "examples": ["δ" * MAX_EXAMPLE_LENGTH] * MAX_EXAMPLES,
                },
            },
        }

        cleaned = validate_guide(payload, served_locales=["el"])

        assert len(cleaned["never_translate"]) == MAX_NEVER_TRANSLATE
        assert len(cleaned["never_translate"][0]) == MAX_NEVER_TRANSLATE_LENGTH
        assert len(cleaned["languages"]["el"]["about"]) == MAX_ABOUT_LENGTH
        assert len(cleaned["languages"]["el"]["tone"]) == MAX_TONE_LENGTH
        assert len(cleaned["languages"]["el"]["avoid"]) == MAX_AVOID_LENGTH
        assert len(cleaned["languages"]["el"]["examples"]) == MAX_EXAMPLES
        assert (
            len(cleaned["languages"]["el"]["examples"][0]) == MAX_EXAMPLE_LENGTH
        )

    @pytest.mark.parametrize(
        ("field", "value", "expected_code"),
        [
            ("about", "a" * (MAX_ABOUT_LENGTH + 1), "about_too_long"),
            ("tone", "a" * (MAX_TONE_LENGTH + 1), "tone_too_long"),
            ("avoid", "a" * (MAX_AVOID_LENGTH + 1), "avoid_too_long"),
            ("examples", ["ok"] * (MAX_EXAMPLES + 1), "too_many_examples"),
            ("examples", ["a" * (MAX_EXAMPLE_LENGTH + 1)], "example_too_long"),
        ],
    )
    def test_language_field_caps_are_refused(self, field, value, expected_code):
        payload = _valid_payload()
        payload["languages"]["el"][field] = value

        with pytest.raises(ValidationError) as caught:
            validate_guide(payload, served_locales=["el", "en"])

        assert _codes(caught.value) == {expected_code}

    def test_never_translate_caps_and_empty_and_duplicate_refused(self):
        too_many = _valid_payload(
            never_translate=[
                f"term-{i}" for i in range(MAX_NEVER_TRANSLATE + 1)
            ]
        )
        with pytest.raises(ValidationError) as caught:
            validate_guide(too_many, served_locales=["el", "en"])
        assert _codes(caught.value) == {"too_many_terms"}

        too_long = _valid_payload(
            never_translate=["x" * (MAX_NEVER_TRANSLATE_LENGTH + 1)]
        )
        with pytest.raises(ValidationError) as caught:
            validate_guide(too_long, served_locales=["el", "en"])
        assert _codes(caught.value) == {"term_too_long"}

        empty_term = _valid_payload(never_translate=["GrooveShop", "   "])
        with pytest.raises(ValidationError) as caught:
            validate_guide(empty_term, served_locales=["el", "en"])
        assert _codes(caught.value) == {"empty_term"}

        duplicate = _valid_payload(never_translate=["GrooveShop", "grooveshop"])
        with pytest.raises(ValidationError) as caught:
            validate_guide(duplicate, served_locales=["el", "en"])
        assert _codes(caught.value) == {"duplicate_term"}

    def test_unknown_keys_are_refused(self):
        top_unknown = _valid_payload(extra="nope")
        with pytest.raises(ValidationError) as caught:
            validate_guide(top_unknown, served_locales=["el", "en"])
        assert caught.value.get_codes() == {
            "non_field_errors": ["unknown_field"]
        }

        # A sent key named like the error envelope's own stays out of it.
        envelope_key = _valid_payload(fields=True)
        with pytest.raises(ValidationError) as caught:
            validate_guide(envelope_key, served_locales=["el", "en"])
        assert caught.value.get_codes() == {
            "non_field_errors": ["unknown_field"]
        }

        nested_unknown = _valid_payload()
        nested_unknown["languages"]["el"]["slogan"] = "nope"
        with pytest.raises(ValidationError) as caught:
            validate_guide(nested_unknown, served_locales=["el", "en"])
        assert _codes(caught.value) == {"unknown_field"}

    def test_a_nul_byte_is_refused_where_postgres_cannot_store_it(self):
        payload = _valid_payload(never_translate=["Groove\x00Shop"])
        payload["languages"]["el"]["tone"] = "Φιλικό\x00"
        payload["languages"]["en"]["examples"] = ["Wel\x00come."]

        with pytest.raises(ValidationError) as caught:
            validate_guide(payload, served_locales=["el", "en"])

        assert caught.value.get_codes() == {
            "never_translate": ["invalid_term"],
            "languages": {
                "el": {"tone": ["invalid_text"]},
                "en": {"examples": ["invalid_example"]},
            },
        }

    def test_unsupported_language_is_refused(self):
        payload = _valid_payload()
        payload["languages"]["fr"] = {"tone": "Chaleureux."}

        with pytest.raises(ValidationError) as caught:
            validate_guide(payload, served_locales=["el", "en"])

        assert _codes(caught.value) == {"unsupported_language"}

    def test_tone_required_in_every_served_language_and_optional_in_others(
        self,
    ):
        missing_en = _valid_payload()
        del missing_en["languages"]["en"]
        with pytest.raises(ValidationError) as caught:
            validate_guide(missing_en, served_locales=["el", "en"])
        assert caught.value.get_codes() == {
            "languages": {"en": {"tone": ["tone_required"]}}
        }

        blank_en = _valid_payload()
        blank_en["languages"]["en"]["tone"] = "   \r\n  "
        with pytest.raises(ValidationError) as caught:
            validate_guide(blank_en, served_locales=["el", "en"])
        assert caught.value.get_codes() == {
            "languages": {"en": {"tone": ["tone_required"]}}
        }

        # When the store only serves Greek, English is optional.
        cleaned = validate_guide(missing_en, served_locales=["el"])
        assert list(cleaned["languages"]) == ["el"]

        cleaned_with_blank_optional = validate_guide(
            blank_en, served_locales=["el"]
        )
        assert cleaned_with_blank_optional["languages"]["en"]["tone"] == ""

    def test_invalid_form_of_address_is_refused(self):
        payload = _valid_payload(form_of_address="casual")

        with pytest.raises(ValidationError) as caught:
            validate_guide(payload, served_locales=["el", "en"])

        assert _codes(caught.value) == {"invalid_form_of_address"}
