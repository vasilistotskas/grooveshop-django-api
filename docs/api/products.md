# Product list and feed API

The two paginated product listings, what each row carries and who reads it. Read this before you add,
remove or move a field of a product payload.

| File | What it does |
|---|---|
| `src/product/views/product.py` | `ProductViewSet`: `list`, `feed`, `get_queryset`, ordering |
| `src/product/serializers/product.py` | `ProductCardSerializer`, `ProductSerializer`, `ProductFeedSerializer`, `ProductRetrieveSerializer` |
| `src/product/managers/product.py` | `for_list`, `for_full_list`, `for_feed` |
| `src/product/filters/product.py` | The filters |

## The two endpoints

| Endpoint | Operation | Serializer | Queryset | Read by |
|---|---|---|---|---|
| `GET /api/v1/product` | `listProduct` | `ProductCardSerializer` | `for_list()` | The storefront's product rails, sitemap and RSS |
| `GET /api/v1/product/feed` | `listProductFeed` | `ProductFeedSerializer` | `for_feed()` and `with_offer_kind()` | The agent gateway's catalogue feeds (`/feeds/*`) |

- Both are open to anyone, answer `404` when the store has the catalogue off, and list active products only.
- Both take the same parameters: every `ProductFilter` filter, `search`, `languageCode`, pagination (12 a
  page by default, at most 100) and `ordering`. For one query they return the same products in the same order.

## What a list row carries

`ProductCardSerializer` carries what the storefront's product card (`app/components/Product/Card.vue` and the
add-to-cart, favourite and notify-me controls it renders), the sitemap and the RSS feed read:

`id`, `translations` (`name` and `description` per language), `embeddedVideos`, `slug`, `category`, `brandName`,
`stock`, `lowStockThreshold`, `active`, `finalPrice`, `effectivePrice`, `priorPrice`,
`announcedDiscountPercent`, `pricePerUnit`, `potentialPoints`, `mainImagePath`, `mainImageWidth`,
`mainImageHeight`, `reviewAverage`, `reviewCount`, `createdAt`, `updatedAt` and `uuid` (the RSS item GUID).

`for_list()` loads no gallery, attributes or variant group. It annotates the like, review-count and
review-average counts, because the list also sorts on `likesCount`.

A product's attributes, gallery (`imagePaths`), variant group (`variantGroup`, `variantGroupTitle`),
`offerKind`, `reductionStartedAt`, net price and VAT fields, weight, counters and SEO texts are not in the
list. The product page (`/product/{id}`) and the feed carry them.

- `ProductSerializer` is the shape wherever a product is nested (cart and order lines, reviews, images,
  recommendations).
- `for_full_list()` is the queryset for a list rendered through it (`src/recommendation/hydrate.py`).
- `for_feed()` adds the highlights, which `ProductFeedSerializer` publishes.

## Ordering

`ordering` takes the keys of `ProductViewSet.ordering_fields`. The default is `-availability_priority, id` (in
stock first). Every ordering ends in the primary key, so products that tie keep one order across pages.

An extra `@action` is unsorted unless it declares an ordering contract (`ordering_for`,
`src/core/filters/camel_case_ordering.py`), so `feed` takes the list's through `action_ordering["feed"]`.

## Change a field

Removing a response field follows the storefront-first rule in `AGENTS.md` ("API fields follow the same
rule"): the storefront release that no longer requires it reaches production first, then Django drops it.
`tests/integration/product/product/test_view_product_feed.py` checks that a list row is the feed row cut
down to the card's fields.

## Product safety: the manufacturer and the warnings

Regulation (EU) 2023/988, art. 19, asks an offer made at a distance to show who makes the product, who
answers for it in the Union when the maker is outside it, what identifies it, and its warnings.

Only the product page's payload (`GET /api/v1/product/{id}`, `ProductRetrieveSerializer`) carries them, as
`productSafety`. No list, feed, favourite or variant does. It is `null` when there is nothing to show:

```json
{
  "manufacturer": {
    "name": "Maker Ltd",
    "postalAddress": "1 Factory Road\nShenzhen 518000, China",
    "email": null,
    "website": "https://maker.example/"
  },
  "responsiblePerson": {
    "name": "Importer IKE",
    "postalAddress": "Peiraios 1\n10552 Athens, Greece",
    "email": "safety@importer.example",
    "website": null
  },
  "translations": {
    "el": { "safetyInformation": "<p>Κίνδυνος πνιγμού.</p>" }
  }
}
```

| Article | Where it comes from |
|---|---|
| 19(a), the manufacturer | `Manufacturer` (`src/product/models/manufacturer.py`): the product's own, else its brand's (`Product.effective_manufacturer`, and `ProductQuerySet.without_manufacturer` as a filter) |
| 19(b), the responsible person "within the meaning of Article 16(1) of this Regulation or Article 4(1) of Regulation (EU) 2019/1020" | The same row's `responsible_*` fields, required when `established_in_eu` is false and refused otherwise |
| 19(c), what identifies the product | Already in the payload: the images, `mpn` (model or type) and `gtin` |
| 19(d), warnings | `ProductTranslation.safety_information`, rich text. A language whose text shows nothing is left out |

- **A store that is the manufacturer** (art. 3(8): it markets the goods under its own name) has one row with
  `is_store`, which holds no details. `product.safety.store_contact` reads the store's legal identity
  (`tenant.legal_identity`, the one its legal pages and invoices print) each time. A detail the store has not
  filled in is `null`, and an address missing its street, city, postcode or country is `null` as a whole. The
  row's admin page says what is missing. It has no responsible person, because every store on the platform is
  established in the Union.
- **A manufacturer is complete or not saved:** a name, a postal address and an email or web address.
  `Manufacturer.clean_fields` says so field by field, and check constraints refuse blank details and details
  the row must not have. One in use cannot be deleted (`PROTECT`).
- **Not every product is covered.** Art. 2(2) leaves out food, feed, medicinal products, living plants and
  animals, animal by-products, plant protection products, antiques and some transport equipment. The platform
  does not know which a product is, so a product without a manufacturer is allowed, and the admin informs
  and never calls it a breach.
- **The admin** lists products without one through the "Manufacturer" filter. The dashboard counts the active
  ones only for a store that has recorded at least one manufacturer, so a store that sells only exempt goods
  never sees the line.
- **Writes** are in the admin only: `ProductWriteSerializer` takes neither the manufacturer nor the safety
  information.
- **Caches:** a manufacturer, a brand and each `INVOICE_SELLER_*` setting purge the `products` surface
  (`src/product/cache_surfaces.py`, `product.signals.purge_products_on_seller_setting`).
- **Product exports** (CSV and XML) write every column of the model, including "Manufacturer" and
  "safety_information" in each language. Read them by column name, not position.

## The price per unit in the feeds

`/product/feed` carries `pricePerUnit`, and the agent gateway writes it into the Google, Meta and ACP feeds
(`internal/feeds/unit.go` in the gateway). The rules behind the price are in
[price-per-unit.md](../price-per-unit.md).

## Products without identifiers

Only the feed returns `hasNoIdentifiers`. It defaults to `false`, even when `gtin` and `mpn` are both empty.

- Staff tick the box beside those fields when they know neither number exists, or mark several products from
  the product list. That action skips, and counts, products that have either number.
- Clear the box before adding an identifier. The form, the API and the action each refuse the two together,
  and the database refuses them on any other path (`product_no_identifiers_empty`).
- Each variant has its own row and declaration.
- Use the store's SKU as an MPN only if the store makes the product and uses that code as its manufacturer
  part number.
