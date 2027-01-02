# The price per unit (`pricePerUnit`)

Goods sold by weight, volume, length or area show what a kilogram, a litre or a metre of them costs, beside
every price. Read this before you show a price somewhere new, or change the net quantity of a product.

| File | What it does |
|---|---|
| `src/product/pricing/per_unit.py` | Works out the amount and the text |
| `src/product/models/product.py` | `net_quantity`, `price_per_unit`, `price_per_unit_at` |
| `src/product/validators.py` | A quantity is above zero |

## The legal rules

| Rule | Text |
|---|---|
| What it is | "the final price, including VAT and all other taxes, for one kilogramme, one litre, one metre, one square metre or one cubic metre of the product or a different single unit of quantity which is widely and customarily used" (Directive 98/6/EC, art. 2(b)) |
| An online shop shows it with the price and the name | «κατ’ ελάχιστο: α) Την τιμή πώλησης ανά συσκευασία προϊόντος, β) την τιμή πώλησης ανά μονάδα μέτρησης της ποσότητας του προϊόντος και γ) την ονομασία του προϊόντος» (decision 91354/2017, art. 2Δ par. 1, added by decision 35952/2023, ΦΕΚ Β' 2542/18.4.2023, in force since 15 May 2023) |
| How it looks | two decimals, €, VAT included, in bold, and «ίσο με το μέγεθος των χαρακτήρων» of the price (art. 2Δ par. 2 and 3) |
| The unit | the kilogram for solids and thick liquids (honey), the litre for liquids, gases and potting soil, the wash for laundry detergents, the piece for non-food goods and vegetables sold by it (art. 2Δ par. 4); the metre or the square metre where that is what a buyer compares (art. 6 par. 3) |
| Goods with a unit of their own | detergents for washing clothes whose pack states its washes («Συνολικός αριθμός πλύσεων ανά συσκευασία») and fabric softeners whose pack states its doses («Συνολικός αριθμός μοναδιαίων δόσεων ανά συσκευασία»): «αναγράφεται η τιμή ανά πλύση ή μοναδιαία δόση, αντίστοιχα»; nappies, sanitary pads and wet wipes: «η τιμή ανά τεμάχιο»; «Για χαρτικά είδη (χαρτί κουζίνας, χαρτί υγείας, χαρτοπετσέτες, χαρτομάντιλα) αναγράφεται η τιμή ανά χιλιόγραμμο (kg)»; other goods on a roll (foil, baking paper, film): «η τιμή ανά τετραγωνικό μέτρο (m2)» (art. 6 par. 4) |
| Exempt | up to 50 g or 50 ml when usually sold by the piece, cosmetics and perfumes, jewellery (art. 2Δ par. 5) |
| Advertisements | "Any advertisement which mentions the selling price ... shall also indicate the unit price" (Directive, art. 3(4)) |
| A reduction | «περιλαμβάνει ... την τιμή μονάδας πριν και μετά την εφαρμογή της μείωσης» (decision 91354/2017, art. 78 par. 2) |

## What the platform does

- **The store writes `Product.net_quantity` and `net_quantity_unit`**, what the pack says it holds.
  Both or neither: the form, the write API and an import check it (`net_quantity_problem`).
- The quantity is never taken from `weight`, which is the parcel's. Food in liquid takes the drained weight
  (Directive, art. 4(2)).
- **Nobody chooses the unit it is shown for.** g and kg give the kilogram, ml and l the litre, the others
  themselves. There is no price per 100 g, because the rules name the whole unit.
- A quantity has up to three decimals (1.488 m², 0.018 m³). A text that can be thousands or decimals
  (`1.500`) is refused in the form and in a file, with how to write each. Read wrong, the price per unit
  would be a thousand times off.
- **The amount is never stored.** It is worked out each time from the price it stands beside.
- **Under half a cent there is none**, because two decimals would say 0,00 €.
- **A pack of exactly one unit has one too.** The Directive lets a price per unit equal to the price be left
  out (art. 3(1)), but art. 2Δ par. 5 does not list it as an exemption, so showing it is right under both.
- **The platform does not know what is exempt.** It cannot tell a cosmetic, or what is usually sold by the
  piece, so the store leaves both boxes empty and the form says for which goods. A product without a
  quantity has no price per unit anywhere.

## Which price it is worked out from

| Where | Price used |
|---|---|
| Product page, lists, search (`Product.price_per_unit`) | `effective_price` and `prior_price`, so a discount and a promotion are in it |
| A wholesale price, a cart line, an offer's price on its row of the product page | That price (`price_per_unit_at`) |
| A quote line | `unitPrice`, before cart promotions |
| The staff product list | `finalPrice` |
| The checkout offer | `offerPrice`, with the price of buying the product alone as `priorAmount` |
| A price-drop email, the favourites notification, a newsletter's product card | The price the message names |

It is in the API as `pricePerUnit`. Order emails and receipts have none: they confirm a purchase and offer
nothing.
