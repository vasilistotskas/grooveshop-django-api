# Product recommendations engine

One engine serves the product suggestions of every store, on the product page, the cart, the empty cart and
the order email. Read this before you touch `src/recommendation/`, `src/product/models/relation.py` or a
surface that shows suggestions. Keep it current when a strategy, surface or tier changes.

## 1. What it must handle

The same code serves a three-product artisan store and a 100,000-SKU catalogue. It is sold as a plan tier,
adds no latency to a page a shopper is on, and treats **cold start as the normal state**, because every new
store has no orders.

| Varies between stores | What breaks if ignored |
|---|---|
| Catalogue size, from nothing to 100k | ORM joins are fine at 200 SKUs and hopeless at 50k |
| Behaviour data, none at first | Co-purchase returns noise or an empty section |
| What "related" means (another colour, the pot for a plant, a compatible accessory) | It cannot be inferred |
| Which of brand, tags and attributes are filled in | Content strategies silently return nothing |
| B2B pricing | The same suggestion has another price per viewer |
| Language (`el`, `en`) | A cached set leaks the wrong language |
| Plan (Trial to Enterprise) | Nothing to sell |

The cart payloads carry no suggestions. The storefront asks `GET /recommendations?surface=cart&seeds=<ids>`
when the strip is on screen, so a cart read or add pays nothing.

## 2. Three commitments

### 2.1 Relations are typed and directional

`ProductRelation(from_product, to_product, relation_type, sort_order)`, with `RelationType` `similar`,
`complementary`, `accessory`, `replacement` or `bundle` (`src/product/enum/relation.py`). It is directional,
because "accessory of" is not symmetric. The type lets a nursery and a phone shop share one engine, and
curated relations are the whole free tier.

### 2.2 Strategies are a registry that advertises availability

It mirrors the adapter registry of `src/shipping/interfaces.py`: an ABC, a `@register_strategy` decorator and a
`_REGISTRY` filled in `AppConfig.ready()`. Every strategy answers `is_available(tenant_ctx)` **before** it is
asked. **A strategy that cannot answer well returns nothing rather than noise.**

Every `StrategyCode` member has a strategy (`tests/unit/recommendation/test_registry.py`), because the slot
admin offers every member. Two signals have no strategy:

- **Semantic similarity** needs an embedder, and no index has one (§6).
- **Viewed together** needs a per-visitor record of product views. Nothing keeps one:
  `Product.view_count` is a bare counter, and `RecommendationEvent` and `SearchClick` cover only views reached
  from a strip or from search. Adding it starts by recording (visitor, product) on the product page's
  view-count call.

### 2.3 Candidates offline, ranking online

Each strategy declares `precompute`.

- **Live** (`curated`, `variant_group`, `category`, `popular`): one to three bounded ORM queries on every request.
  `candidates_for(seed_ids, limit)` answers all seeds in a fixed number of queries. Live keeps a new product
  beside its siblings at once.
- **Precomputed** (`attributes`, `co_purchase`): written by Celery into `RecommendationCandidate`, the top 50
  per product and strategy, and read with one `IN` query.

So the query count of a request is bounded by the number of strategies, never by seeds or candidates. The
candidate table is the seam between a strategy's executor and its reader, and the admin's
**Recommendation candidates** list shows it.

**A request never computes candidates.** A product with no rows is answered without them, because "nothing to
say" is far more common than "not computed yet".

| Writer | When | What it writes |
|---|---|---|
| `tasks.recompute_candidates_for_product` | A save of the `Product`, or of a `ProductRelation` from it | That product's rows |
| `tasks.recompute_all_candidates` (beat `recompute-recommendation-candidates`, 04:00 per store) | Nightly | Every active product, 200 seeds at a time |

Both write nothing while a store's suggestions are off (`context.recommendations_active`: the plan flag and the
store's switch). A rebuild replaces every row of its seeds, so a strategy that became unavailable stops being
served.

## 3. Pipeline

```
OFFLINE (Celery)                          ONLINE (request, or the order email)
Product / relation save                   GET /api/v1/recommendations
  └─ dispatch_on_commit ──┐                 └─ slot config for the surface
Nightly fanout (04:00)    │                 └─ candidates: live strategies + table for precomputed
  └─ full pass ───────────┤                    (no seed, empty cart: each seedless strategy's store_wide)
                          ▼                 └─ guard, weight, diversify, cut
              RecommendationCandidate       └─ hydrate via ProductSerializer(for_full_list())
              (per schema, top 50)          └─ items, with the reason per item
                                                      │
                                                      ▼
                                            RecommendationEvent (impression, click, attach)
                                                      │
                          nightly fanout (05:00) learning.learn_weights → RecommendationSlot.weights
```

Dispatch is always `tenant.celery.dispatch_on_commit(task, kwargs={...})`, never a raw
`transaction.on_commit`: it captures the schema when registered, and by commit time the connection has usually
snapped back to `public`. Pass primary keys and primitives, as keyword arguments. Receivers connected in
`ready()` use a `dispatch_uid` and `weak=False`, or a closure is garbage-collected and the signal stops firing.

## 4. Strategies and surfaces

The strategies are in `src/recommendation/strategies/`. A strategy below the store's plan is skipped, so a
preset can name it and it starts contributing after an upgrade.

| Code | Signal | Executor | Declines when | Lowest plan |
|---|---|---|---|---|
| `curated` | `ProductRelation` rows | Live, one query | Never: merchant intent wins | Trial |
| `variant_group` | `Product.variant_group` | Live | The product has no group | Trial |
| `category` | Same category (0.8), then sibling categories (0.6), then the parent's subtree (0.5); within a tier by `click_score`, `view_count` | Live, exactly three queries | The product has no category | Trial |
| `popular` | `click_score`, `view_count`, `likes_count`, `discount_percent` | Live, one store-wide query | Never: last-resort filler, **at most 1 slot** beside a seed; the whole answer for the empty cart | Trial |
| `attributes` | Shared attribute values, tags and brand, scored by Jaccard over each product's full set | Precomputed | The store filled in none of the three | Basic |
| `co_purchase` | `P(candidate \| seed)` over non-canceled orders of the last `RECOMMENDATION_CO_PURCHASE_WINDOW_DAYS` (180); a pair in fewer than `RECOMMENDATION_CO_PURCHASE_MIN_SUPPORT` (5) orders is dropped | Precomputed | Fewer than `RECOMMENDATION_CO_PURCHASE_MIN_ORDERS` (50) orders with two or more lines | Pro |

`attributes` does not look candidates up through a feature carried by more than
`RECOMMENDATION_ATTRIBUTES_MAX_FEATURE_PRODUCTS` (500) active products, because it would make every product a
candidate of every other. The feature still counts in each product's set size, so the score stays a true
Jaccard.

Chain order, weights, `limit`, `min_fill` and `price_band_ratio` are data per store per surface, a
`RecommendationSlot` row. It is seeded from the store's vertical preset (`presets.py`, keyed by
`Tenant.vertical`) at provisioning and on every deploy, and editable in the admin. Seeding never overwrites an
edited row; **Reset to preset** does. A chain that yields fewer than `min_fill` items returns nothing, and the
storefront hides the section. The cart and out-of-stock presets use `min_fill = 1`, because one complementary
item is a real suggestion there.

| Surface | Seeds | Where it renders |
|---|---|---|
| `pdp` | The product | Product page |
| `out_of_stock` | The product | Product page, when sold out |
| `cart` | Every basket line | Cart page and drawer, `GET /recommendations` with the line product ids as `seeds` |
| `empty_cart` | **None** | Cart page, when empty |
| `order_email` | The order's products | The confirmation email (`order_received`, `order_payment_confirmed`) |

- `empty_cart` is the one **seedless** surface (`enum.SEEDLESS_SURFACES`). Only strategies with `seedless = True`
  answer it (today `popular`), through `store_wide`, and `FILLER_CAP` does not apply.
  `RecommendationSlot.clean()` refuses any other strategy there.
- `order_email` (`order_email.py`) runs the same `suggest()` when `send_order_confirmation_email` renders. It
  shows names linked to product pages (`emails/base/_suggestions.html` and `.txt`), with no prices, because an
  email has no viewer to apply a B2B group to. The sent strip is
  recorded as an `impression` with the order's customer and cart. A failure is logged and the email goes out
  without it.

## 5. Ranking and attribution

For the seeds *S*, the engine merges every strategy's candidates, then:

1. **Guards.** Drops anything inactive, out of stock, soft-deleted, in *S* or in the `exclude` list, and anything
   outside the price band: the slot's `price_band_ratio` around a seed's discounted price.
2. **Scores.** `score = Σ w[strategy] · candidate.score`, plus a bonus when a product is a candidate for more
   than one seed, which turns the cart surface into "complete the order". **A candidate with a `curated`
   contribution sorts before every one without.** Otherwise several inferred strategies agreeing on one
   product would out-sum the merchant's choice.
3. **Diversifies.** Beside a seed, `popular` fills at most one slot (`FILLER_CAP`). No category fills more than
   `limit − 1` slots, except on the product page, which is the category.
4. **Cuts** to `limit`, and returns `[]` under `min_fill`.

Every item carries `reason = (strategy, relation_type, score)`. The storefront renders it as a translated label
keyed by the enum, never free text.

### Weight learning

`learn_slot_weights` (`learning.py`, beat `learn-recommendation-weights`, 05:00 per store) updates every enabled
slot with `learn_weights` on, which is the default and part of the preset. Per surface and strategy over
`RECOMMENDATION_LEARNING_WINDOW_DAYS` (30), the attach rate is `attach` rows over `impression` rows.

- A strategy with fewer than `RECOMMENDATION_LEARNING_MIN_IMPRESSIONS` (200) impressions keeps its weight.
- The best measured rate weighs 1.0, and every other one `its rate ÷ the best`, never below
  `RECOMMENDATION_LEARNING_WEIGHT_FLOOR` (0.05), because a strategy weighted to zero could never earn its way
  back.
- If no measured strategy attached anything, nothing changes.

Turn `learn_weights` off on a slot to set weights by hand. Clicks are recorded but not learned from: attach is
the commercial signal. `curated` is a tier of its own, so its weight only orders curated candidates.

### Attach attribution

`events.record_attach_events` runs on `order_confirmed`: at creation for an order paid offline, when payment
settles for a card order, and never for a card order nobody paid. An order line attaches to an impression of
its product by the first that matches, recorded in `matched_by`:

| `matched_by` | Identity | Window |
|---|---|---|
| `impression` | The impression id the line carries | none |
| `cart` | The same cart, from the order's `metadata.cart_snapshot` and the events' `X-Cart-Id` | `RECOMMENDATION_ATTACH_CART_WINDOW_HOURS` (24) |
| `user` | The same signed-in customer | `RECOMMENDATION_ATTACH_USER_WINDOW_DAYS` (7) |

The first is exact and the only one a first-visit guest has, because the strip is shown before any cart
exists. The storefront remembers the impression when a shopper follows a tile
(`useRecommendationAttribution`, per tab, one hour) and sends it as `recommendationImpressionId` on the next
add to cart; `CartItem` stores it and checkout copies it to `OrderItem`. All three are recorded so they can be
compared. Each attach row copies the impression's surface, strategy and position. One row per (order,
product, impression).

## 6. Semantic similarity is not built

No `semantic` strategy and no embedder exist. Before you add one:

- **It must be good in Greek.** A small multilingual model that runs inside Meilisearch scores far below BM25
  on Greek, and plain BM25 beats every single dense model measured. So semantic joins the chain; it never
  replaces the others. Measure recall on **product names** on staging before any store gets it.
- The models good enough for Greek need more memory than the Meilisearch limit of either environment, so plan
  the memory or a separate embedding service.
- The settings path goes through `src/meili/dataclasses.py` (`MeiliIndexSettings`), `src/meili/models.py`
  (`MeiliMeta` and `get_meili_settings()`, which is not generic), `src/meili/_client.py::with_settings()` (omit the
  key when unset, so other indexes are not reset) and `ProductTranslation.MeiliMeta`.
- The index is per language (`ProductTranslation`), so filter similar documents on `language_code` and
  deduplicate by `master_id`.

Add the `StrategyCode`, the strategy and its data source in one change (§9.1).

## 7. Data model (store schema)

| Model | Fields | Notes |
|---|---|---|
| `product.ProductRelation` | `from_product`, `to_product`, `relation_type`, `sort_order` | Unique (from, to, type); `from != to`; sortable per `from_product` |
| `recommendation.RecommendationSlot` | `surface`, `strategy_chain`, `weights`, `learn_weights`, `limit`, `min_fill`, `price_band_ratio`, `enabled` | One row per surface; `strategy_chain` is validated in `json_schemas.py` |
| `recommendation.RecommendationCandidate` | `product`, `candidate`, `strategy`, `score`, `relation_type`, `computed_at` | Unique (product, candidate, strategy); indexed (product, strategy, -score) |
| `recommendation.RecommendationEvent` | `surface`, `strategy`, `seed`, `product`, `position`, `kind`, `impression_id`, `session_key`, `cart_uuid`, `user`, `order`, `matched_by`, `event_key`, `created_at` | `kind` is `impression`, `click` or `attach` |
| `CartItem` and `OrderItem` `.recommendation_impression_id` | Nullable UUID | Latest add wins; both cart-to-order paths of `CheckoutService` copy it |

- `attach` rows are unique per order, product and impression. `impression` and `click` rows are unique per
  `event_key` (`tenant.celery.dispatch_key`), so another copy of one dispatch writes nothing
  ([deferred-dispatch.md](deferred-dispatch.md)); `attach` rows have none.
- `cart_uuid` is the journey identity, because the cart row is one per customer.
- Events are kept `RECOMMENDATION_EVENT_RETENTION_DAYS` (90), which cannot be shorter than the longest window
  above.

**Gating is two-tier.** `Tenant.recommendations_enabled` (the plan flag, `IsRecommendationsEnabled`) and the
store's `PRODUCT_SUGGESTIONS_ENABLED` setting (`IsRecommendationsRuntimeEnabled`). Either off and both endpoints
answer `404`. Clients read the two as the `product_suggestions` feature of `TenantConfig.features`. The order
email, the candidate rebuilds and the learning read the same two through
`context.recommendations_active()`.

## 8. Caching

**Cache candidates (per product, shared by every viewer), never results (per viewer).** Keys are schema-scoped
(`tenant.cache.make_tenant_key`).

- The `recommendations` surface (`cache_surfaces.py`) is invalidated by `Product`, `ProductCategory`,
  `ProductRelation` and `RecommendationSlot`, so a curated relation shows on the next request.
- A save of `stock` alone purges nothing, except when a product sells out or comes back. The engine reads stock
  live, so a sold-out product never reaches a strip. Only an "only N left" line on a cached strip can lag, for
  the handler's 300 s fresh window plus its stale window.
- `RecommendationCandidate` is not listed, because the nightly pass rewrites it row by row;
  `recompute_all_candidates` purges once at the end.

The engine itself caches one thing: the store's `TenantContext` (`context.py`: plan, product count, whether
brands, tags and attributes exist, order counts) for 300 s.

- The cache key holds the field names, because a release that adds or drops a field must never read what the
  previous release cached.
- The build is a fixed number of queries, joining `django_content_type` because django-tenants clears that
  cache on every schema switch.
- The plan is read from the real `Tenant` row, and an unknown plan ranks as Trial.

Serialize outside the cache, so pricing and language apply fresh.

### The storefront

`app/composables/useProductSuggestions.ts` asks for the answer and reports what is shown and clicked.
`Product/Suggestions.vue`, webside's own `Product/Suggestions.vue` and the cart drawer draw it.

| Request | Route | Nitro cache |
|---|---|---|
| A product (product page, out of stock) | `server/api/products/[id]/recommendations.get.ts` | Keyed by seed, surface, limit, exclude and language; an hour fresh, a day stale |
| A basket, or the empty cart | `server/api/recommendations.get.ts` | Keyed by surface, limit, language and the **sorted seeds**; five minutes fresh, 30 minutes stale |

- Both keys include the store, and both routes use the handler name `productRecommendations`, so one purge
  reaches both.
- The basket route is cached too, because the answer does not depend on who asks. Two carts of the same
  products share one entry. `useB2BPricing` swaps in wholesale prices on the client; they are never cached.
- The product page strip is also server-rendered into cached `/products/**` pages.

**The read endpoint writes no event.** An impression is one showing:

- The strip reports it once it is **seen** with items (`useListVisibility`), not when it mounts, and again when
  what it shows changes (`useRecommendationTracking`).
- `recommendation_event` mints its id and records it with that request's session, cart and customer. An
  impression that brings its own id is `400` `impression_id_minted`.
- Clicks and the next add to cart carry that id, with the cart's identity headers, so an `attach` can be
  matched later.

## 9. Common tasks

### 9.1 Add a strategy

1. Subclass `RecommendationStrategy` in `strategies/<code>.py`: set `code`, `label`, `min_plan` and `precompute`,
   and implement `is_available` (call `super()` first) and `candidates`. Override `candidates_for` to answer all
   seeds in a bounded number of queries; it is required for a live strategy and is what batches a precomputed
   one. A strategy for the empty cart sets `seedless = True` and implements `store_wide`.
2. Add the code to `StrategyCode` (`enum.py`) **in the same change**, and to the presets that should use it.
3. Import the module in `strategies/__init__.py`, which is what runs `@register_strategy`.
4. Test in `tests/unit/recommendation/test_strategies.py`: each decline, the happy path, and an equal query count
   for one seed and three. `test_engine.py` covers guards, ranking and diversity with stubs (the `stub` fixture
   restores the registry).

### 9.2 Add a surface

Add it to `Surface`, give it a preset entry and the place that renders it. On the storefront that is
`Product/Suggestions.vue` with a `title.<surface>` key, and the page that hosts it, in every design. Outside the
storefront, it is the code that calls `suggest()`. A surface with no seed joins `SEEDLESS_SURFACES`. A cached
route's key must hold everything the answer depends on, and nothing per viewer. Add the surface to the table in
§4: every slot the admin offers must render somewhere.

### 9.3 Add a vertical preset

Add the member to `tenant.enum.StoreVertical` and its entry to `presets.PRESETS`. The two must be the same set,
and each preset covers every `Surface` and passes `RecommendationSlot.clean()`
(`tests/unit/recommendation/test_presets.py`). The platform sets a store's vertical on the Tenant row. The
PreSync job's `backfill_recommendation_slots [--schema <name>] [--vertical <name>] [--dry-run]` seeds missing
slots on every deploy.

## 10. Plan ladder

Only each strategy's `min_plan` is enforced (`strategies/base.plan_allows`, ranking Trial < Basic < Pro <
Enterprise; an unknown plan is Trial). Every surface and the weight learning are open to every store with
suggestions on.

| Capability | Trial | Basic | Pro, Enterprise |
|---|---|---|---|
| Curated relations, variant group, category, popular | yes | yes | yes |
| Attribute, tag and brand similarity | no | yes | yes |
| Co-purchase | no | no | yes, once its threshold is met |

- Events are collected on every tier, so the platform can learn presets from free stores too; only reporting
  is gated.
- **Curated relations are not capped on any tier.** Curation is the merchant's own work and what makes a small
  store's strips good; the ladder sells the inferred strategies.
- Not built or offered: semantic similarity and viewed-together (§2.2), a thank-you surface, per-strategy
  analytics and A/B of chains.
