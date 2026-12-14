"""The regions ``seed_all`` creates for each country that exists
(``RegionFactory.custom_seed``), keyed by the country's alpha-2.
``fields`` are further ``Region`` columns of a row."""

from typing import NotRequired, TypedDict

from region.data.greece import GREEK_REGIONS


class RegionSeed(TypedDict):
    alpha: str
    names: dict[str, str]
    fields: NotRequired[dict[str, int | list[str]]]


COUNTRY_REGIONS_MAPPING: dict[str, list[RegionSeed]] = {
    "GR": [
        {
            "alpha": region.code,
            "names": {"el": region.el, "en": region.en},
            "fields": {
                "sort_order": region.sort_order,
                "postcode_prefixes": list(region.postcode_prefixes),
            },
        }
        for region in GREEK_REGIONS
    ],
    "GB": [
        {
            "alpha": "ENG",
            "names": {"el": "Αγγλία", "en": "England"},
        },
        {
            "alpha": "SCT",
            "names": {"el": "Σκωτία", "en": "Scotland"},
        },
        {
            "alpha": "WLS",
            "names": {"el": "Ουαλία", "en": "Wales"},
        },
        {
            "alpha": "NIR",
            "names": {
                "el": "Βόρεια Ιρλανδία",
                "en": "Northern Ireland",
            },
        },
    ],
    "DE": [
        {
            "alpha": "BW",
            "names": {
                "el": "Βάδη-Βυρτεμβέργη",
                "en": "Baden-Württemberg",
            },
        },
        {
            "alpha": "BY",
            "names": {"el": "Βαυαρία", "en": "Bavaria"},
        },
        {
            "alpha": "BE",
            "names": {"el": "Βερολίνο", "en": "Berlin"},
        },
        {
            "alpha": "BB",
            "names": {
                "el": "Βρανδεμβούργο",
                "en": "Brandenburg",
            },
        },
        {
            "alpha": "HB",
            "names": {"el": "Βρέμη", "en": "Bremen"},
        },
        {
            "alpha": "HH",
            "names": {"el": "Αμβούργο", "en": "Hamburg"},
        },
        {"alpha": "HE", "names": {"el": "Έσση", "en": "Hesse"}},
        {
            "alpha": "MV",
            "names": {
                "el": "Μεκλεμβούργο-Πομερανία",
                "en": "Mecklenburg-Western Pomerania",
            },
        },
        {
            "alpha": "NI",
            "names": {
                "el": "Κάτω Σαξονία",
                "en": "Lower Saxony",
            },
        },
        {
            "alpha": "NW",
            "names": {
                "el": "Βόρεια Ρηνανία-Βεστφαλία",
                "en": "North Rhine-Westphalia",
            },
        },
        {
            "alpha": "RP",
            "names": {
                "el": "Ρηνανία-Παλατινάτο",
                "en": "Rhineland-Palatinate",
            },
        },
        {
            "alpha": "SL",
            "names": {"el": "Σάαρλαντ", "en": "Saarland"},
        },
        {
            "alpha": "SN",
            "names": {"el": "Σαξονία", "en": "Saxony"},
        },
        {
            "alpha": "ST",
            "names": {
                "el": "Σαξονία-Άνχαλτ",
                "en": "Saxony-Anhalt",
            },
        },
        {
            "alpha": "SH",
            "names": {
                "el": "Σλέσβιχ-Χολστάιν",
                "en": "Schleswig-Holstein",
            },
        },
        {
            "alpha": "TH",
            "names": {"el": "Θουριγγία", "en": "Thuringia"},
        },
    ],
}
