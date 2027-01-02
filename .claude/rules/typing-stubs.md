---
paths:
  - "typings/**"
  - "tests/unit/test_typing_stubs.py"
---

# Typing stubs

`ty` types Django models from django-stubs (field types, nullability, forward foreign keys). `typings/` holds
what that does not cover, found through `extra-paths`.

- **A dependency with no types** gets a partial stub package (PEP 561): `djmoney-stubs` types `MoneyField`,
  `phonenumber_field-stubs` types `PhoneNumberField`, `parler-stubs` types `TranslatedFields`,
  `simple_history-stubs` types `HistoricalRecords`.
- Such a stub is read instead of the module it names, so its functions take the module's own parameters
  (`tests/unit/test_typing_stubs.py`).
- **Where a dependency's stubs are wrong or miss what the project adds** (the tenant wrapper on
  `django.db.connection`, `UserAccount` as the user model, Celery tasks from `shared_task`, `CustomCache`, a private
  member the project uses), `typings/` holds a copy of that stub file with only those statements changed.
- `tests/unit/test_typing_stubs.py` fails when a copy differs from its installed original in anything else.
- A string foreign-key target needs an explicit annotation, and so does a translated field read on its model
  (nullable where the column is).
