# Product list and feed API

The two paginated product listings and who reads each.

**Source of truth:** `src/product/views/product.py` (`ProductViewSet`:
`list`, `feed`, `get_queryset`, `action_ordering`), `src/product/urls.py`,
`src/product/serializers/product.py` (`ProductCardSerializer`,
`ProductSerializer`, `ProductFeedSerializer`, `ProductRetrieveSerializer`), `src/product/managers/product.py`
(`for_list`, `for_full_list`, `for_feed`), `src/product/filters/product.py`, and the generated
`schema.yml`. Where this page and the code disagree, the code wins.

## Endpoints

| Endpoint | Operation | Serializer | Queryset | Read by |
|---|---|---|---|---|
| `GET /api/v1/product` | `listProduct` | `ProductCardSerializer` | `for_list()` | the storefront's product rails, sitemap and RSS |
| `GET /api/v1/product/feed` | `listProductFeed` | `ProductFeedSerializer` | `for_feed()` + `with_offer_kind()` | the agent gateway's catalogue feeds (`/feeds/*`) |

Both are `AllowAny` behind `IsCatalogueEnabled` (404 when the store has
the catalogue off), list active products only, and take the same query
parameters: every `ProductFilter` filter, `search`, `languageCode`, the
pagination parameters (default page size 12, maximum 100) and `ordering`.
For one query they return the same products in the same order.

## The list row is a product card

`ProductCardSerializer` carries what the storefront's product card
(`app/components/Product/Card.vue` and the add-to-cart, favourite and
notify-me controls it renders), the sitemap and the RSS feed read:
`id`, `translations` (`name` and `description` per language), `slug`,
`category`, `brandName`, `stock`, `lowStockThreshold`, `active`,
`finalPrice`, `effectivePrice`, `priorPrice`, `announcedDiscountPercent`,
`pricePerUnit`, `potentialPoints`, `mainImagePath`, `mainImageWidth`, `mainImageHeight`,
`reviewAverage`, `reviewCount`, `createdAt`, `updatedAt` and `uuid` (the RSS
item GUID).

`for_list()` loads the translations, the category, the counts, the announced
discount and the main image, and no gallery, attributes or variant group. The
like, review-count and review-average annotations are there although the card
shows only the review ones: the list sorts on `likesCount` too.

A product's attributes, gallery (`imagePaths`), variant group
(`variantGroup`, `variantGroupTitle`), `offerKind`, `reductionStartedAt`,
the net price and VAT fields, weight, counters and SEO copy are not in the
list. The product page (`/product/{id}`) and the feed carry them.
`ProductSerializer` is the shape wherever a product is nested (cart and order
lines, reviews, images, recommendations). `for_full_list()` is the queryset for
a list rendered through it (`src/recommendation/hydrate.py`); `for_feed()` adds
the highlights, which `ProductFeedSerializer` publishes on top of that shape.

## Ordering

`ordering` accepts the keys in `ProductViewSet.ordering_fields`; the
default is `-availability_priority, id` (in stock first). Every ordering
ends in the primary key, so products that tie keep one order across pages.

An extra `@action` is unsorted unless it declares an ordering contract
(`src/core/filters/camel_case_ordering.py`, `ordering_for`), so `feed` opts
into the list's own through `action_ordering["feed"]`.

## Changing either shape

Removing a field from a response follows the storefront-first rule in
`AGENTS.md` ("API fields follow the same rule"): the storefront release that
no longer requires the field reaches production first, then Django drops it.
`tests/integration/product/product/test_view_product_feed.py` pins that a
list row is the feed row cut down to the card's fields.

## Product safety: the manufacturer and the warnings

Regulation (EU) 2023/988 (general product safety), art. 19, asks an offer made
at a distance to show who makes the product, who answers for it in the Union
when the maker is outside it, what identifies it, and its warnings. Only the
product page's own payload (`GET /api/v1/product/{id}`,
`ProductRetrieveSerializer`) carries them, as `productSafety`; no list, feed,
favourite or variant grows. It is `null` when there is nothing at all to show:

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
| 19(a), the manufacturer | `Manufacturer` (`src/product/models/manufacturer.py`): the product's own, else its brand's (`Product.effective_manufacturer`; `ProductQuerySet.without_manufacturer` is the same rule as a filter) |
| 19(b), the responsible person "within the meaning of Article 16(1) of this Regulation or Article 4(1) of Regulation (EU) 2019/1020" | the same row's `responsible_*` fields, required when `established_in_eu` is false and refused otherwise |
| 19(c), what identifies the product | already in the payload: the images, `mpn` (its model or type) and `gtin` |
| 19(d), warnings | `ProductTranslation.safety_information`, rich text; a language whose text shows nothing is left out of `translations` |

- **A store that is the manufacturer** (art. 3(8): it markets the goods under
  its own name) has one row with `is_store`, which holds no details.
  `product.safety.store_contact` reads the store's legal identity
  (`tenant.legal_identity`, the one its legal pages and invoices print) each
  time. A detail the store has not filled in is `null`, and an address missing
  its street, city, postcode or country is `null` as a whole. The row's admin
  page says what is missing. It has no responsible person: every
  store on the platform is established in the Union.
- **A manufacturer is complete or it is not saved**: a name, a postal address
  and an email or a web address. `Manufacturer.clean_fields` says so field by field,
  and check constraints refuse blank details, and details the row must not have. One in use cannot be
  deleted (`PROTECT`).
- **Caches**: a manufacturer, a brand and each `INVOICE_SELLER_*` setting purge
  the `products` surface (`src/product/cache_surfaces.py`,
  `product.signals.purge_products_on_seller_setting`).
- **Not every product is covered.** Art. 2(2) leaves out food, feed,
  medicinal products, living plants and animals, animal by-products, plant
  protection products, antiques and some transport equipment. The platform does
  not know which of these a product is, so a product without a manufacturer is
  allowed, and the admin's texts inform and never call it a breach.
- **The admin** lists the products without one with the product list's
  "Manufacturer" filter. The dashboard counts the active ones only for a store
  that has recorded at least one manufacturer, so a store that sells only what
  the rules leave out never sees the line.
- **The product exports** (CSV and XML) write every column of the model, so
  they gain "Manufacturer" after the brand and "safety_information" in each
  language's columns. Read them by the column's name, not its position.
- The write API (`ProductWriteSerializer`) takes neither the manufacturer nor
  the safety information: the admin is the only place that writes them.

## The price per unit in the feeds

`/product/feed` carries `pricePerUnit`; the Google and Meta feeds, which the agent
gateway writes from it, do not send it yet (grooveshop-agent-gateway#324). What a
writer needs to know: the pack's `quantity` and `unit` are Google's
`unit_pricing_measure`, and one of `per` is `unit_pricing_base_measure`. Google
writes `m2` as `sqm`, `m3` as `cbm` and `piece` as `ct`, and has no unit for a wash
or a dose. It takes two decimals, and a quantity can have three. The rules behind the
price are in [`price-per-unit.md`](../price-per-unit.md).

## Products without identifiers

Only the feed returns `hasNoIdentifiers`. It defaults to false even when
`gtin` and `mpn` are both empty. Staff can tick the box beside those fields
when they know neither number exists, or mark several products from the
product list. The action skips and counts products with either number.
Clear the box before adding an identifier. The form, the API and the
action each refuse the two together in their own words, and the database
refuses them on any other path (`product_no_identifiers_empty`). Each variant
has its own row and declaration. Use the store's SKU as an MPN only if the store makes
the product and uses that code as its manufacturer part number.
