# Agent actions: the catalogue

Each area's actions: what they take, what they refuse and why. How an action is
declared, run, proposed and recorded is in [`agent-actions.md`](agent-actions.md).
The code wins over this page.

## Blog (`src/agent/actions/blog.py`, scopes `admin:blog:write` and `admin:blog:read`, store feature `blog`)

| Action | Tier | Permission | What it does |
|---|---|---|---|
| `create_post` | A | `blog.add_blogpost` | Creates a post as a draft: its texts by language (`title` required in each language given, `subtitle` as the excerpt, `body`, the SEO fields), and optionally a `category`, `tags` (active ones, at most `MAX_TAGS_PER_POST`), a `level` (1 easy, 2 medium, 3 advanced) and a `cover`. |
| `update_draft_post` | A | `blog.change_blogpost` | Changes a draft: only what is given. A `level` is set, not removed: a person removes one in the admin. `tags` replaces the post's tags; a language the post lacks is added. A post that is published or scheduled is refused: 409 `post_is_published`. |
| `update_published_post` | B | `blog.change_blogpost` | The same input and rules for a published or scheduled post, proposed for a person to approve. A draft is refused: 409 `post_is_draft`. |

- **Nothing publishes.** No input can set `is_published`, `published_at` or
  `featured` (a field the serializer does not declare is dropped), so there
  is no way to publish: a person does it in the admin. A draft is not in
  search (`BlogPostTranslation.meili_filter`) and every public read hides it.
- **Editing live text is tier B.** `update_published_post` is a proposal a
  person approves; `update_draft_post` applies at once. Both write through one
  function that reads the post again under a row lock and refuses the state
  that is not theirs, so a draft published meanwhile, or a post returned to
  draft, is left as it is. Its `current_state` (`blog.published_post_now`)
  holds what the input names: the texts given, the category, the level, the
  tags and the cover, so an edit of one of those made in the admin since answers 409
  `proposal_stale`, and an edit of anything else does not. It refuses a draft
  itself (`post_is_draft`), so nothing is proposed for one. The post stays
  published, with its author and category. Only the texts the input names are
  written (`inputs.save_texts`): saving a whole translation row would
  normalise its other columns again.
- **The cover is a library image.** `cover` is the id of a `MediaAsset`
  (`builder`); its file is copied to the post's own image, so deleting the
  asset later leaves the cover. An AI app never fetches an image from a link
  (owner's decision, 12 Dec 2026).
- **No author.** `BlogAuthor` belongs to a store account and an AI app acts
  for a platform identity, so a draft has no author, and neither category nor
  tags are required. Nothing publishes such a draft: `BlogPost.save` refuses
  `is_published` without an author and a category
  (`refuse_publication_without_author_or_category`; the storefront parses both
  as required on every post, so a post without either answered a 422 for the
  blog). Every publication goes through that save: the admin form (its fields
  are required), the bulk action (leaves incomplete drafts as drafts and says
  so), the staff API (a 400 with `fields`) and scheduling. A published post,
  live or scheduled, cannot drop either on save, and deleting its
  `BlogAuthor` or `BlogCategory` (a category also when its parent is deleted,
  `CASCADE`) returns it to a draft (`is_published=False`, keeping
  `published_at`) in the same transaction (`pre_delete` receivers in
  `src/blog/signals.py`). Each post is saved, so a live one leaves search and
  the caches like any unpublished post.
- **Texts.** Title, subtitle, body and the SEO fields, through
  `inputs.texts_input`. `create_post` needs a title in every language it
  gives. Both updates refuse a title given with nothing visible in it and need
  one for a language the post does not have yet (400 `title_required` under `translations`); a
  language the post has keeps its title when the input leaves it out. A post
  deleted between the check of the input and the locked read answers the 400
  an unknown `post` gets (`does_not_exist`).
- Body HTML goes through the same `RichTextField` policy as the admin: markup
  it would drop is refused (400), never silently lost.
- The `AgentChange` record keeps `category`, `tags`, `cover` and, for either
  update, `post`: ids, never the text.
- **Reads** are read actions under `admin:blog:read` (`blog.view_blogpost`),
  behind the blog plan:

  | Action | What it does |
  |---|---|
  | `list_posts` | `{count, results}` of posts, most recently changed first: id, slug, title, `state` (`draft`, `scheduled` or `published`), category, dates. Inputs: `state`, `search` (title or address, at most `SEARCH_MAX_LENGTH` characters), and the paging every list read takes (below). |
  | `get_post` | One post: the same fields plus the texts of every language, tags, `level` and the cover path. An unknown id is a 400 on `post`, as for a write. |

  A post's category and tags are ids from `list_blog_categories` and
  `list_blog_tags`, below.

## The ids the writes take, and one object in full

Read actions, run at `POST .../actions/<name>/read`. An area's reads need its
store feature; orders have none. A name per language is
`translations: {"el": {...}, "en": {...}}`, the shape the writes take.

**Paging** (`paging.py`): every list takes `limit` (at most
`STAFF_AGENT_LIST_LIMIT`, its default) and `offset` (at most `OFFSET_MAX`)
and answers `{count, results}`.

| Action | Scope, permission, feature | What it answers |
|---|---|---|
| `list_blog_categories` | `admin:blog:read`, `blog.view_blogcategory`, `blog` | The tree: `id`, `parentId`, names. |
| `list_blog_tags` | `admin:blog:read`, `blog.view_blogtag`, `blog` | The active tags: `id`, names. |
| `list_product_categories` | `admin:catalog:read`, `product.view_product`, `catalogue` | The tree, hidden ones included: `id`, `parentId`, `active` (its own switch), names. |
| `list_product_tags` | the same | `id`, `active`, labels. |
| `list_brands` | the same | `id`, `name`. |
| `list_vat_rates` | the same | `id`, `value` (percent). |
| `get_product` | the same | Texts, ids (`category`, `brand`, `tags`, `vat`), `sku`, `slug`, `gtin`, `mpn`, `price` (before VAT), `discountPercent`, `finalPrice` (with VAT and the discount), `effectivePrice` (an automatic promotion included; null until computed), `stock`, `active`, `imagePaths`. Never the cost price (`product.manage_cost_price` is the owner's). A deleted product is a 400 on `product`. |
| `get_order_next_statuses` | `admin:orders:read`, `order.view_order` | `status` and `nextStatuses`: the moves `ALLOWED_TRANSITIONS` (`order.lifecycle.service`) admits, kept to processing, shipped, delivered and completed (`order.lifecycle.next_steps.next_statuses`, which the order's admin page reads too). An order that has not left is offered none when its payment went back in full, or its online payment was canceled with nothing collected (`Order.ships_nothing`). |
| `list_promotions` | `admin:promotions:read`, `promotion.view_promotion`, `promotions` | Newest first: name, `state` (draft, scheduled, live or ended: `Promotion.state`), benefit, scope, window. |
| `get_promotion` | the same | All of the above, the description, the products and categories it names and excludes (each list as `{ids, count}`, at most `STAFF_AGENT_LIST_LIMIT` ids, deleted products left out), its conditions and limits, and the newest coupon codes no customer is named on (at most `STAFF_AGENT_LIST_LIMIT`, with `codeCount`). A personal code is only counted (`personalCodeCount`). |

A registry read takes a permission of its scope's own app only, so tags and
VAT rates are read under `product.view_product`. A name never repeats one of
the gateway's own tools, which would leave the action out.

## Product categories, tags and reviews (`catalog_taxonomy.py`, `reviews.py`)

| Action | Tier | Permission, feature | What it does |
|---|---|---|---|
| `create_category` | A | `product.add_productcategory`, `catalogue` | A **hidden** category, optionally under `parentCategory`; a name in every language given. |
| `update_category_texts` | B | `product.change_productcategory`, `catalogue` | Name, description, footer text, SEO texts, only those named (`inputs.save_texts`). |
| `set_category_active` | B | `product.change_productcategory`, `catalogue` | Shows or hides it. Hiding takes its subcategories off the storefront too (`CategoryQuerySet.active_branch`), but its products stay on sale: they have their own switch. The page counts both. Showing it publishes its texts and its address, made from its first name (`publishes`). |
| `create_tag` | B | `tag.add_tag`, `catalogue` | A tag is live once it exists. |
| `rename_tag` | B | `tag.change_tag`, `catalogue` | Its labels; a language left out keeps its label. |
| `moderate_review` | B | `product.change_productreview`, `product_reviews` | `approve` or `reject`, through `ProductReviewQuerySet.moderate` as the admin's buttons. The page shows the rating, the customer's words and the store's answer, if the review has one; a rating or comment changed since answers 409 `proposal_stale`. |

The catalogue actions are under `admin:catalog:write`, the review one under
`admin:reviews:write`. Moving a category in the tree and deleting anything
stay in the admin.

## Products (`catalog_products.py`, inputs in `product_inputs.py`; scope `admin:catalog:write`, feature `catalogue`)

| Action | Tier | Permission | What it does |
|---|---|---|---|
| `create_product` | A | `product.add_product` | Always inactive. Texts (a name in every language given), `vat`, `price` and `finalPrice`, optionally `category`, `brand`, `tags` (at most `MAX_PRODUCT_TAGS`), `sku`, `gtin`, `mpn`, `stock`, `photos` (at most `MAX_PRODUCT_PHOTOS`). |
| `update_inactive_product` | A | `product.change_product` | The same fields on a product not on sale that no customer holds (below); 409 `product_is_active` or `product_is_held` otherwise. |
| `update_live_product` | B | `product.change_product` | Texts, category, tags of a product on sale, or of one off sale that a customer holds; 409 `product_is_inactive` otherwise. Like `update_inactive_product`, it writes only the texts it is given (`inputs.save_texts`). |
| `set_price` | B | `product.change_product` | `price` and `finalPrice`, the product's discount kept. |
| `set_stock` | B | `product.change_product` | The units in stock, through `StockManager.set_stock` (stock log reason `ai_app`). |
| `set_product_active` | B | `product.change_product` | On sale or off. Putting it on sale publishes its texts, address, price (also with the promotions running now), VAT, stock, category, brand, tags, codes and photos, so the proposal's page shows them all and a change to one answers 409 `proposal_stale` (`publishes`). |

- **A product off sale can still be seen.** The order and favourites answers
  nest the product as it is now, on sale or not: a customer keeps the name
  and photo of what they bought. So one that an order, a favourite, a cart, a
  review or an alert holds (`held_by_shoppers`) is changed only with an
  approval: `update_live_product`, `set_price` and `set_stock` take it; its
  other fields and photos are a person's to change. Anything else about a
  product not on sale is unreachable for shoppers: the images, tags, variants
  and tagged-item answers follow the detail route's rule, and a shopper cannot
  save it, set an alert on it or, unless they bought it, review it.
- **The address** is made from the first name a product had and stays when the
  name changes, so the page of `set_product_active` shows it.
- **Promotions running now.** `finalPrice` leaves them out, so both pages also
  say what shoppers will pay with them (`product.pricing.service.price_paid`),
  and a promotion that starts, ends or changes that price before the approval
  answers `proposal_stale`.
- **A price is a pair.** `Product.price` is before VAT and shoppers pay
  `final_price`, so both are given and refused (400 `price_mismatch`) unless
  `final_price` is what the product's own arithmetic makes of `price` at its
  VAT rate and discount. Not every amount exists: at 24% VAT no price before
  VAT makes 10.00 (8.06 makes 9.99, 8.07 makes 10.01). A price is saved with
  `Product.save`, which keeps the 30-day price record.
- **Photos** are media library images (`find_media`, which needs
  `admin:builder:read`), copied into the product's own files and added to the
  ones it has; the first is the main one if it has none.
- **Customers may be told** of a lower price or a product back in stock
  (`src/product/signals.py`), those who saved it or set an alert, where the
  store has either; the actions' descriptions and the proposal's page say so.
  Only for a product on sale. What changed while it was not is told when it
  returns, against the price and stock shoppers last saw
  (`src/product/news.py`), and the page of `set_product_active` says so.
- **A sale moves the stock**, so a proposal to set it is refused as
  `proposal_stale` if one happens before the approval: an old count must not
  overwrite a sale.
- The change is credited to the person in the product's history. Never: the
  cost price, B2B price lists, loyalty points, deleting a product.


## Orders (`orders.py`; scope `admin:orders:write`, `order.change_order`)

Both are tier C: they reach the customer.

| Action | What it does |
|---|---|
| `set_order_status` | Forward only: processing, shipped, delivered, completed, through `OrderLifecycleService.update_order_status`. A move the order's status does not allow is 409 `invalid_status_transition` and names the allowed ones, as is preparing or shipping an order that is not to be sent (`Order.ships_nothing`: its payment went back in full, or its online payment was canceled with nothing collected). Canceling, returning and refunding stay in the admin (money, stock, return documents, loyalty points). |
| `add_tracking` | `trackingNumber` and `shippingCarrier`, through `add_tracking_info`, which also moves a processing order to shipped. Only an order in processing or shipped (409 `order_not_ready_for_tracking`: a pending one may still be waiting for its card payment), not a processing one that is not to be sent (409 `invalid_status_transition`, as above), never the number of a canceled voucher of the order (409 `canceled_voucher_number`), and no other number than its own on one whose courier voucher from this platform can still be canceled, or was asked for (409 `order_has_voucher`). |

The proposal's page says what is known of the payment, for every move: an
unpaid or refunded order moves as a paid one does. The payment status is part
of what a proposal compares, so one that changes before the approval (a
refund) answers 409 `proposal_stale`. So does a request for the order's courier
voucher made since, which shipping the order would end
([Shipping](order/shipping.md)). The page also says what follows: the
customer's emails (the shipping email goes out once, when the order is shipped
and has its tracking; one the store turned off does not), the message in the
account of a customer who has one, which needs no tracking, the receipt that
shipping can issue and send to myDATA (`handle_order_shipped`), and the loyalty
points and referral reward that completing can give.

## Promotions (`promotions.py`, inputs in `promotion_inputs.py`; scope `admin:promotions:write`, feature `promotions`)

| Action | Tier | Permission | What it does |
|---|---|---|---|
| `create_promotion` | A | `promotion.add_promotion` (a `code` also `promotion.add_promotioncode`) | Always switched off; texts, benefit, scope, lists (at most `MAX_PROMOTION_ITEMS`), conditions, limits, window, and optionally one coupon `code`. |
| `update_inactive_promotion` | A | `promotion.change_promotion` | The same on one that is off (409 `promotion_is_active` otherwise); a code given is added. Only the texts given are written (`inputs.save_texts`). |
| `set_promotion_active` | B | `promotion.change_promotion` | On or off. Switching it on publishes its texts, benefit, scope, lists, conditions, window and codes, so the proposal's page shows them all and a change to one answers 409 `proposal_stale` (`publishes`). The page also says when it changes shown prices, that a code of it is shown to every shopper, where no usage limit is set, and names the other promotions switched on in the same period. |

- **Switching on needs a complete promotion** (`promotion.activation`): the
  specific-products or -categories scope names some, a free gift names exactly
  one product, a coupon promotion has an active code. The admin's form and
  bulk action hold to the same checks; saving a draft does not need them.
- **A code is public.** The offers page and the checkout's coupon picker show
  a code that is not personal and not single-use (`publishable_code_q`), and
  one made here is neither. Single-use and personal codes stay in the admin.
- **Every code an app wrote is read.** The page lists the first codes made
  (`_CODES_SHOWN`), and a promotion that has as many takes no more from an app (400 `too_many_codes`).
- No overlap check exists or is added: `stackable` and `priority` decide how
  promotions combine.
