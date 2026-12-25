# CONTAINS Operator Documentation

## Overview

The CONTAINS operator is an **experimental Meilisearch feature** that enables substring matching within field values. This allows for more flexible filtering compared to exact match or prefix matching.

⚠️ **Warning**: This is an experimental feature and must be explicitly enabled in Meilisearch before use.

## Enabling the Feature

### Using Management Command

```bash
uv run python manage.py meilisearch_enable_experimental --feature containsFilter
```

### Using Meilisearch API Directly

```bash
curl -X PATCH 'http://localhost:7700/experimental-features' \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer YOUR_MASTER_KEY' \
  --data-binary '{
    "containsFilter": true
  }'
```

### Verifying Feature Status

```bash
curl -X GET 'http://localhost:7700/experimental-features' \
  -H 'Authorization: Bearer YOUR_MASTER_KEY'
```

Expected response (it lists every experimental flag; only this one matters here):
```json
{
  "containsFilter": true,
  ...
}
```

The flag can also be set at launch with `MEILI_EXPERIMENTAL_CONTAINS_FILTER`
(`--experimental-contains-filter`).

## Usage

### Django QuerySet API

The CONTAINS operator is available through the `__contains` lookup in the IndexQuerySet API.

The engine accepts CONTAINS only on a field in the index's `filterable_fields`. Today the product and blog indexes filter on no free-text field ([index settings](index-settings.md)): `name`, `title` and `category_name` are not filterable, so the examples below are rejected by the engine until such a field is added to `MeiliMeta.filterable_fields` and the settings are applied (`meilisearch_apply_settings --all-tenants`). No code in the project uses the lookup.

```python
from product.models import ProductTranslation

# Find products with "laptop" anywhere in the name
results = ProductTranslation.meilisearch.filter(name__contains="laptop")

# Find products whose category name contains "pro"
results = ProductTranslation.meilisearch.filter(category_name__contains="pro")

# Combine with other filters
results = ProductTranslation.meilisearch.filter(
    name__contains="laptop", language_code="en", active=True
)
```

### Generated Filter Syntax

The `__contains` lookup generates Meilisearch filter expressions using the CONTAINS operator:

```python
# Django QuerySet
ProductTranslation.meilisearch.filter(name__contains="laptop")

# Generated Meilisearch filter
'name CONTAINS "laptop"'
```

The value is wrapped in double quotes, with `\` and `"` backslash-escaped.

### Case Sensitivity

By default, CONTAINS performs **case-insensitive** matching:

```python
# All of these will match "Laptop Pro 15"
ProductTranslation.meilisearch.filter(name__contains="laptop")
ProductTranslation.meilisearch.filter(name__contains="LAPTOP")
ProductTranslation.meilisearch.filter(name__contains="Laptop")
```

## Supported Field Types

`_add_contains_filter` (`src/meili/querysets.py`) validates the **value**
you pass, not the field it's applied to — any string value is accepted
regardless of which field it's filtered against. Only a non-string value
(e.g. an `int`, `bool`, or `None`) raises `TypeError` client-side.

Meilisearch itself only accepts a filter on an attribute listed in the
index's `filterableAttributes`, i.e. the model's `MeiliMeta.filterable_fields`.
The index filters only on what the search views use (see
[index settings](index-settings.md)), so the only string field either
index can filter is `language_code`: `CONTAINS` on `name`, `title` or
`category_name` is rejected by the engine until that field is added to
`MeiliMeta.filterable_fields`. (`category` and `brand` are integer ids;
`description` and `body` are searchable but **not** filterable, and `sku`
is not indexed at all.) The examples on this page use `name` and `title` to show the
syntax; they need that field added first.

### ✅ Valid Usage

```python
# String fields, string values
ProductTranslation.meilisearch.filter(name__contains="laptop")
BlogPostTranslation.meilisearch.filter(title__contains="guide")

# A string value against a numeric/boolean/date field does NOT raise —
# the CONTAINS filter is still generated and sent to Meilisearch.
# Whether it matches anything (or Meilisearch rejects it) is a
# Meilisearch-side concern, not something this code validates.
ProductTranslation.meilisearch.filter(effective_price__contains="99")
```

### ❌ Invalid Usage

```python
# Non-string VALUE - raises TypeError, regardless of field
ProductTranslation.meilisearch.filter(effective_price__contains=99)
# TypeError: CONTAINS operator only supports string values, not int. ...

ProductTranslation.meilisearch.filter(active__contains=True)
# TypeError: CONTAINS operator only supports string values, not bool. ...

BlogPostTranslation.meilisearch.filter(created_at__contains=None)
# TypeError: CONTAINS operator only supports string values, not NoneType. ...
```

## Examples

### Product Search

```python
from product.models import ProductTranslation

# Find all laptops (matches "Laptop", "Gaming Laptop", "Laptop Pro", etc.)
laptops = ProductTranslation.meilisearch.filter(
    name__contains="laptop", language_code="en"
)

# Find products with "wireless" in the name
wireless_products = ProductTranslation.meilisearch.filter(
    name__contains="wireless", active=True
)

# Find products with model numbers containing "X1"
x1_products = ProductTranslation.meilisearch.filter(name__contains="X1")
```

### Blog Post Search

```python
from blog.models import BlogPostTranslation

# Find blog posts with "tutorial" in title
tutorials = BlogPostTranslation.meilisearch.filter(
    title__contains="tutorial", is_published=True
)

# Find posts with "Python" in the title (needs `title` in
# `MeiliMeta.filterable_fields`; `body` is not filterable)
python_posts = BlogPostTranslation.meilisearch.filter(
    title__contains="Python", language_code="en"
)
```

### Complex Queries

```python
# Combine CONTAINS with other lookups
results = ProductTranslation.meilisearch.filter(
    name__contains="pro",
    effective_price__gte=500,
    effective_price__lte=2000,
    language_code="en",
    active=True,
)

# Multiple CONTAINS filters
results = ProductTranslation.meilisearch.filter(
    name__contains="laptop", category_name__contains="gaming"
)
```

## Performance Considerations

### Index Size Impact

CONTAINS filtering may be slower than exact match or prefix matching, especially on large indexes. Consider these optimizations:

1. **Use searchCutoffMs**: Set a timeout to prevent long-running queries
   ```python
   class MeiliMeta(IndexMixin.MeiliMeta):
       search_cutoff_ms = 1500  # 1.5 second timeout
   ```

2. **Combine with other filters**: Narrow down results before applying CONTAINS
   ```python
   # Better performance
   results = ProductTranslation.meilisearch.filter(
       category=3,  # category id - narrow down first
       name__contains="laptop",  # Then apply CONTAINS
   )
   ```

3. **Use full-text search when possible**: For general text search, use the search query instead of CONTAINS
   ```python
   # Prefer this for general search
   results = ProductTranslation.meilisearch.search("laptop")

   # Use CONTAINS for specific substring filtering
   results = ProductTranslation.meilisearch.filter(name__contains="X1")
   ```

### Query Optimization

```python
# ❌ Slow: CONTAINS with a very common substring and no other filters
results = ProductTranslation.meilisearch.filter(name__contains="e")

# ✅ Better: Combine with specific filters
results = ProductTranslation.meilisearch.filter(
    category=3, active=True, name__contains="wireless"
)

# ✅ Best: Use full-text search for general queries
results = ProductTranslation.meilisearch.search("wireless electronics")
```

## Error Handling

### Type Validation

```python
from product.models import ProductTranslation

try:
    # This will raise TypeError — the VALUE (99, an int) is not a string.
    # A string value like effective_price__contains="99" would NOT raise here.
    results = ProductTranslation.meilisearch.filter(
        effective_price__contains=99
    )
except TypeError as e:
    print(f"Error: {e}")
    # Error: CONTAINS operator only supports string values, not int. ...
```

### Feature Not Enabled

If the experimental feature is not enabled, Meilisearch will return an error:

```python
try:
    results = ProductTranslation.meilisearch.filter(name__contains="laptop")
except Exception as e:
    print(f"Error: {e}")
    # Meilisearch rejects the filter, saying CONTAINS needs the
    # `containsFilter` experimental feature
```

**Solution**: Enable the feature using the management command:
```bash
uv run python manage.py meilisearch_enable_experimental --feature containsFilter
```

## Comparison with Other Lookups

### Exact Match (`__exact` or no suffix)

```python
# Exact match - only matches "Laptop Pro 15" exactly
ProductTranslation.meilisearch.filter(name="Laptop Pro 15")
ProductTranslation.meilisearch.filter(name__exact="Laptop Pro 15")
```

### CONTAINS

```python
# Substring match - matches any product with "Pro" in the name
# "Laptop Pro 15", "MacBook Pro", "Pro Gaming Mouse", etc.
ProductTranslation.meilisearch.filter(name__contains="Pro")
```

### Full-Text Search

```python
# Full-text search - uses Meilisearch ranking and typo tolerance
# Best for general search queries
ProductTranslation.meilisearch.search("laptop pro")
```

## Best Practices

### 1. Use for Specific Substring Matching

CONTAINS is ideal for finding specific substrings like model numbers or codes:

```python
# Find products with model number containing "X1"
ProductTranslation.meilisearch.filter(name__contains="X1")
```

### 2. Combine with Other Filters

Always combine CONTAINS with other filters to improve performance:

```python
# Good: Narrow down by category first
ProductTranslation.meilisearch.filter(category=3, name__contains="pro")

# Bad: CONTAINS on entire index
ProductTranslation.meilisearch.filter(name__contains="pro")
```

### 3. Prefer Full-Text Search for General Queries

Use full-text search for general text queries:

```python
# ✅ Use search() for general queries
ProductTranslation.meilisearch.search("gaming laptop")

# ❌ Don't use CONTAINS for general search
ProductTranslation.meilisearch.filter(name__contains="gaming").filter(
    name__contains="laptop"
)
```

### 4. Set Search Cutoff

Always configure searchCutoffMs to prevent long-running queries:

```python
class ProductTranslation(models.Model):
    class MeiliMeta(IndexMixin.MeiliMeta):
        search_cutoff_ms = 1500  # 1.5 second timeout
        # ... other settings
```

### 5. Prefer CONTAINS on Genuinely Textual Fields, and Always Pass a String Value

The lookup only validates that the **value** is a `str` — it does not check
that the field itself is textual. Passing a string against a numeric/boolean/
date field won't raise in Python, but it's still the wrong tool for the job:

```python
# ✅ String fields, string values
name__contains = "laptop"
category_name__contains = "wireless"

# ⚠️ Doesn't raise, but semantically wrong — use range/exact lookups instead
price__contains = "99"  # Use price__gte, price__lte instead
active__contains = "true"  # Use active=True instead
created_at__contains = "2024"  # Use date range filters instead

# ❌ Non-string VALUE - raises TypeError
price__contains = 99
```

## Testing

The real coverage lives in `tests/unit/meili/test_contains_operator.py`, which
drives `IndexQuerySet` against a mock model and asserts the generated filter
string and the `TypeError` on non-string values. Run it with:

```bash
uv run pytest tests/unit/meili/test_contains_operator.py
```

## Troubleshooting

### Feature Not Enabled

**Error**: Meilisearch rejects the filter because CONTAINS requires the `containsFilter` experimental feature

**Solution**:
```bash
uv run python manage.py meilisearch_enable_experimental --feature containsFilter
```

### Type Error on Non-String Value

**Error**: `TypeError: CONTAINS operator only supports string values, not int. ...`

This is raised when the **value** passed to `__contains` isn't a string —
`effective_price__contains="99"` (a string value) does NOT raise; only a
non-string value like `effective_price__contains=99` (an int) does.

**Solution**: Use appropriate lookup for the field type:
```python
# ❌ Wrong (non-string value)
ProductTranslation.meilisearch.filter(effective_price__contains=99)

# ✅ Correct
ProductTranslation.meilisearch.filter(
    effective_price__gte=99, effective_price__lte=999
)
```

### Slow Query Performance

**Problem**: CONTAINS queries are slow

**Solutions**:
1. Set searchCutoffMs timeout
2. Combine with other filters to narrow results
3. Use full-text search instead for general queries
4. Consider indexing strategy (smaller indexes perform better)

## References

- [Meilisearch CONTAINS Documentation](https://www.meilisearch.com/docs/capabilities/filtering_sorting_faceting/advanced/filter_expression_syntax)
- [Experimental Features](https://www.meilisearch.com/docs/resources/help/experimental_features_overview)
- `src/meili/querysets.py` — the `IndexQuerySet` implementation
- [Search API Documentation](../api/search.md)
- [Meilisearch Discord](https://discord.gg/meilisearch) for engine-side questions
