"""The per-store settings and their declared defaults.

``EXTRA_SETTINGS_DEFAULTS`` is read through
``core.store_settings.store_setting``; its validator paths are data.

One unit: this is one data catalogue, a single list of the settings
django-extra-settings reads as a whole (each a ``name``, ``type``, default
``value`` and optional ``validator`` path), with what a shop owner reads
about the setting beside it. It holds no logic to separate, and the one
place a default lives is this list, so splitting it across modules would
only mean joining the pieces back into the one list the library takes."""

from django.conf import settings as django_settings
from django.utils.functional import lazy
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _

_STREAK_MAX_DAYS = lazy(lambda: django_settings.LOYALTY_STREAK_MAX_DAYS, int)()
_STREAK_MAX_GRACE_DAYS = lazy(
    lambda: django_settings.LOYALTY_STREAK_MAX_GRACE_DAYS, int
)()

# Store settings are per-store rows read through
# ``core.store_settings.store_setting``, which falls back to the value
# declared below. django-extra-settings would otherwise answer a missing
# row with a same-named attribute of the settings first.
EXTRA_SETTINGS_FALLBACK_TO_CONF_SETTINGS = False

# The library reads ``name``, ``type``, ``value`` and ``validator``. The other
# keys are ours (``admin.setting_texts`` reads them) and never reach a store's
# row, so a text changes with the release:
#
# ``subject``  the group the admin lists it in (``setting_texts.SUBJECTS``);
#              ``platform`` keeps it from a store's own team.
# ``label``    the name a shop owner knows it by.
# ``help``     what it does and what happens when it changes, in one or two
#              sentences written from the code that reads the setting, with
#              the values it accepts.
# ``unit``     what a number counts (``setting_texts.UNITS``).
# ``none``     what 0, an empty text or an empty list means, in words.
# ``choices``  the values it can have, in words. A JSON list's: its items'.
# ``example``  what to type, for a value that is JSON.
#
# The list is in the order the admin shows it.
EXTRA_SETTINGS_DEFAULTS = [
    # ── store ─────────────────────────────────────────────────────────────
    {
        "name": "CATALOGUE_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "store",
        "label": _("Product catalogue"),
        "help": _(
            "Shows your products, their categories and the product search. "
            "Off, visitors find none of them, and the cart, favourites, "
            "gift cards, product alerts and suggestions are off too."
        ),
    },
    {
        "name": "CART_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "store",
        "label": _("Cart and new orders"),
        "help": _(
            "Lets visitors put products in a cart and order. Off, the "
            "products can still be seen but nobody can order; the orders "
            "you already have stay as they are."
        ),
    },
    {
        "name": "CUSTOMER_ACCOUNTS_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "store",
        "label": _("Customer accounts"),
        "help": _(
            "Lets customers sign up and sign in. Off, everybody orders as a "
            "guest, signed-in customers are signed out, and favourites, "
            "reviews, blog comments, loyalty and wholesale are off too; no "
            "customer data is deleted."
        ),
    },
    {
        "name": "SOCIAL_LOGIN_PROVIDERS",
        "type": "json",
        "value": ["*"],
        "validator": "tenant.validators.validate_social_login_providers_setting",
        "subject": "store",
        "label": _("Sign-in with Google, Facebook and others"),
        "help": _(
            "Which outside accounts a customer can sign in with. A star "
            "means every one the platform offers, and an empty list means "
            "none."
        ),
        "none": _("No outside account"),
        "choices": {
            "*": _("All available"),
            "google": "Google",
            "facebook": "Facebook",
        },
        "example": '["google", "facebook"]',
    },
    {
        "name": "CONTACT_EMAIL",
        "type": "string",
        "value": "",
        "subject": "store",
        "label": _("Contact email, if the profile has none"),
        "help": _(
            "Where contact form messages and replies to your emails go when "
            "the Store Profile has no contact email. If the profile has "
            "one, that is used and this changes nothing."
        ),
    },
    # Store presence (contact page, footer badge, LocalBusiness
    # schema.org). All default empty — a tenant without them simply
    # renders no hours/geo anywhere.
    {
        "name": "BUSINESS_HOURS",
        "type": "json",
        "value": {},
        "validator": "tenant.validators.validate_business_hours_setting",
        "subject": "store",
        "label": _("Opening hours"),
        "help": _(
            "The hours you are open each day, in 24-hour time; all seven "
            "days are needed, and null means closed that day. Visitors see "
            "them on the contact page, with an open or closed sign in the "
            "footer, and Google reads them; empty shows no hours."
        ),
        "example": (
            "{\n"
            '  "timezone": "Europe/Athens",\n'
            '  "schedule": {\n'
            '    "mon": {"opens": "09:00", "closes": "17:00"},\n'
            '    "tue": {"opens": "09:00", "closes": "17:00"},\n'
            '    "wed": {"opens": "09:00", "closes": "17:00"},\n'
            '    "thu": {"opens": "09:00", "closes": "17:00"},\n'
            '    "fri": {"opens": "09:00", "closes": "17:00"},\n'
            '    "sat": null,\n'
            '    "sun": null\n'
            "  }\n"
            "}"
        ),
    },
    {
        "name": "STORE_OFFICES",
        "type": "json",
        "value": [],
        "validator": "tenant.validators.validate_store_offices_setting",
        "subject": "store",
        "label": _("Shops and offices"),
        "help": _(
            "The addresses and phone numbers customers can visit or call, "
            "up to 10. They appear in the footer and on the contact page; "
            "the registered address on your receipts is a separate setting."
        ),
        "example": (
            "[\n"
            "  {\n"
            '    "label": "Κατάστημα Αθήνας",\n'
            '    "street": "Ερμού 1",\n'
            '    "postal": "105 63",\n'
            '    "city": "Αθήνα",\n'
            '    "phones": ["+30 210 0000000"],\n'
            '    "i18n": {"en": {"label": "Athens shop", "street": "1 Ermou St", "city": "Athens"}}\n'
            "  }\n"
            "]"
        ),
    },
    {
        "name": "STORE_GEO_LAT",
        "type": "string",
        "value": "",
        "validator": "tenant.validators.validate_latitude_setting",
        "subject": "store",
        "label": _("Map position: latitude"),
        "help": _(
            "The first of the two numbers of your place on the map, for "
            "example 40.565129. With the longitude it puts the pin on your "
            "store's map and tells Google where you are; empty shows no "
            "place."
        ),
    },
    {
        "name": "STORE_GEO_LNG",
        "type": "string",
        "value": "",
        "validator": "tenant.validators.validate_longitude_setting",
        "subject": "store",
        "label": _("Map position: longitude"),
        "help": _(
            "The second of the two numbers of your place on the map, for "
            "example 22.119096. It works only together with the latitude."
        ),
    },
    {
        "name": "FEEDBACK_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "store",
        "label": _("Feedback page"),
        "help": _(
            "A page where visitors tell you what they think of the store. "
            "Off, the page is gone; what you have already received stays."
        ),
    },
    {
        "name": "CONTACT_ATTACHMENTS_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "store",
        "label": _("Files on the contact form"),
        "help": _(
            "Lets anybody, without signing in, attach files to a message on "
            "the contact form. The files get no public address: only your "
            "team can open them, from the message in the admin."
        ),
    },
    {
        "name": "CONTACT_ATTACHMENTS_MAX_COUNT",
        "type": "int",
        "value": 3,
        "validator": "core.setting_validators.validate_whole_from_one_setting",
        "subject": "store",
        "label": _("Files per message"),
        "help": _(
            "How many files one contact message can carry, from 1 to 20. "
            "More than that are refused."
        ),
        "unit": "files",
    },
    {
        "name": "CONTACT_ATTACHMENTS_MAX_MB",
        "type": "int",
        "value": 10,
        "validator": "core.setting_validators.validate_whole_from_one_setting",
        "subject": "store",
        "label": _("Largest file on the contact form"),
        "help": _(
            "How big each file can be, from 1 to 25 MB. A bigger file is "
            "refused; a number above 25 counts as 25."
        ),
        "unit": "megabytes",
    },
    {
        "name": "CONTACT_ATTACHMENTS_TYPES",
        "type": "string",
        "value": "application/pdf",
        "validator": "contact.attachments.validate_attachment_types_setting",
        "subject": "store",
        "label": _("Kinds of files on the contact form"),
        "help": _(
            "Which kinds of files are accepted, separated by commas: "
            "application/pdf, image/jpeg, image/png, application/zip or "
            "image/vnd.dwg. The store looks inside the file, not at its "
            "name, and refuses every other kind."
        ),
    },
    # ── appearance ────────────────────────────────────────────────────────
    {
        "name": "ANNOUNCEMENT_BAR",
        "type": "json",
        "value": {},
        "validator": "tenant.validators.validate_announcement_bar_setting",
        "subject": "appearance",
        "label": _("Announcement bar"),
        "help": _(
            "One line above the header on every page, for example for free "
            "shipping; enabled set to false hides it. Change the id to show "
            "it again to visitors who closed it."
        ),
        "example": (
            "{\n"
            '  "enabled": true,\n'
            '  "text": "Δωρεάν μεταφορικά για αγορές άνω των 50 €",\n'
            '  "shortText": "Δωρεάν μεταφορικά άνω των 50 €",\n'
            '  "code": "AUTUMN10",\n'
            '  "link": "/products",\n'
            '  "color": "primary",\n'
            '  "dismissible": true,\n'
            '  "id": "autumn",\n'
            '  "i18n": {"en": {"text": "Free shipping on orders over €50"}}\n'
            "}"
        ),
    },
    {
        "name": "AUTH_PANEL",
        "type": "json",
        "value": {},
        "validator": "tenant.validators.validate_auth_panel_setting",
        "subject": "appearance",
        "label": _("Picture beside the sign-in form"),
        "help": _(
            "The photo and the line of text next to the sign-in and sign-up "
            "forms. Empty, the store's logo is shown there."
        ),
        "example": (
            "{\n"
            '  "imageUrl": "/media/uploads/sign-in.jpg",\n'
            '  "tagline": "Καλώς ήρθατε",\n'
            '  "i18n": {"en": {"tagline": "Welcome"}}\n'
            "}"
        ),
    },
    {
        "name": "FUNDING_BANNER",
        "type": "json",
        "value": {"enabled": False},
        "validator": "tenant.validators.validate_funding_banner_setting",
        "subject": "appearance",
        "label": _("EU funding strip (ΕΣΠΑ)"),
        "help": _(
            "The logos of an EU or ΕΣΠΑ programme at the very top of every "
            "page, with a link to the page about it. Enabled set to false "
            "hides it; while it is true, the image with its width and height "
            "in pixels, its description (alt) and the link are required."
        ),
        "example": (
            "{\n"
            '  "enabled": true,\n'
            '  "image": "/media/uploads/espa.png",\n'
            '  "width": 1200,\n'
            '  "height": 120,\n'
            '  "alt": "Ευρωπαϊκή Ένωση, ΕΣΠΑ 2021-2027",\n'
            '  "link": "/espa",\n'
            '  "i18n": {"en": {"alt": "European Union, NSRF 2021-2027",\n'
            '                  "image": "/media/uploads/espa-en.png",\n'
            '                  "width": 1200, "height": 120}}\n'
            "}"
        ),
    },
    {
        "name": "MOBILE_BOTTOM_NAV_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "appearance",
        "label": _("Tab bar on phones"),
        "help": _(
            "The bar with home, search and cart at the bottom of the screen "
            "on phones. Off, visitors use the menu at the top."
        ),
    },
    {
        "name": "STICKY_ADD_TO_CART_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "appearance",
        "label": _("Buy button that stays on screen"),
        "help": _(
            "A small bar with the add to cart button that appears on a "
            "product page once the main button has scrolled away."
        ),
    },
    {
        "name": "CART_DRAWER_SUGGESTIONS_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "appearance",
        "label": _("Suggestions in the cart panel"),
        "help": _(
            "Up to two suggested products in the panel that opens when "
            "something is added to the cart. They appear only while product "
            "suggestions are on; the cart page is not affected."
        ),
    },
    {
        "name": "RECENTLY_VIEWED_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "appearance",
        "label": _("Recently viewed products"),
        "help": _(
            "A row on the home page with the products a visitor looked at "
            "before. Only visitors who accepted personalisation in the "
            "cookie choices see it."
        ),
    },
    {
        "name": "PRODUCT_ASSURANCES_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "appearance",
        "label": _("Delivery, payment and returns box"),
        "help": _(
            "The box under the buy button with the delivery time, shipping "
            "cost, payment methods and return period. A line without "
            "information in your settings is left out."
        ),
    },
    {
        "name": "EXTERNAL_LINKS_NEW_TAB_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "appearance",
        "label": _("Links to other sites open in a new tab"),
        "help": _(
            "Every link in your texts that leads to another site opens in a "
            "new tab. Links to your own pages keep what you chose in the "
            "editor."
        ),
    },
    # ── products ──────────────────────────────────────────────────────────
    {
        "name": "PRODUCT_REVIEWS_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "products",
        "label": _("Product reviews"),
        "help": _(
            "Reviews and stars on the product pages, and the form to write "
            "one. Off, they are hidden everywhere; the reviews you have are "
            "kept and come back when you turn it on."
        ),
    },
    {
        "name": "PRODUCT_REVIEWS_PURCHASE_REQUIRED",
        "type": "bool",
        "value": True,
        "subject": "products",
        "label": _("Only buyers write reviews"),
        "help": _(
            "A customer can review only a product they bought. Off, every "
            "signed-in customer can; a buyer's review keeps its verified "
            "purchase mark either way."
        ),
    },
    {
        "name": "ACCOUNT_REVIEWS_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "products",
        "label": _("My reviews page"),
        "help": _(
            "The page in a customer's account that lists the reviews they "
            "wrote. Off, only that page goes; the reviews on the product "
            "pages stay."
        ),
    },
    {
        "name": "FAVOURITES_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "products",
        "label": _("Favourites"),
        "help": _(
            "The hearts on products and the favourites page in the "
            "customer's account, with a note there when a favourite drops "
            "in price or is back in stock. Off, all of these go."
        ),
    },
    {
        "name": "PRODUCT_ALERTS_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "products",
        "label": _("Email when back in stock or cheaper"),
        "help": _(
            "Lets a visitor ask for an email when a product is back in "
            "stock or its price drops. Off, nobody can ask and no such "
            "email is sent."
        ),
    },
    {
        "name": "PRICE_HISTORY_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "products",
        "label": _("Price history"),
        "help": _(
            "A button on the product page that shows how the price changed "
            "over time, with its lowest and highest. It shows only prices "
            "your store has already published."
        ),
    },
    {
        # Runtime half of the recommendations gate (plan half is
        # Tenant.recommendations_enabled). Fails CLOSED like every
        # commercial surface: a store opts in, it is never on by
        # accident. See docs/recommendations-engine.md §7.
        "name": "PRODUCT_SUGGESTIONS_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "products",
        "label": _("Product suggestions"),
        "help": _(
            "Rows of suggested products on the product page, in the cart "
            "and where something is out of stock. Your plan must include "
            "them too."
        ),
    },
    # ── orders ────────────────────────────────────────────────────────────
    {
        "name": "STOCK_RESERVATION_TTL_MINUTES",
        "type": "int",
        "value": 30,
        "validator": "order.setting_validators.validate_reservation_ttl_minutes_setting",
        "subject": "orders",
        "label": _("Stock kept during checkout"),
        "help": _(
            "How long the products of a customer who is checking out are "
            "kept for them. After that other customers can buy them again; "
            "at least 1."
        ),
        "unit": "minutes",
    },
    {
        "name": "ORDER_ONLINE_PAYMENT_HOLD_MINUTES",
        "type": "int",
        "value": 30,
        "validator": "order.setting_validators.validate_hold_minutes_setting",
        "subject": "orders",
        "label": _("Time to pay online"),
        "help": _(
            "How long a customer has to pay an online order, and how long "
            "its stock is kept meanwhile; then the order is canceled and "
            "the stock is free again. From 30 to 1092. It never exceeds the "
            "longest time to pay; raise that one first."
        ),
        "unit": "minutes",
    },
    {
        "name": "ORDER_ONLINE_PAYMENT_MAX_HOLD_MINUTES",
        "type": "int",
        "value": 60,
        "validator": "order.setting_validators.validate_max_hold_minutes_setting",
        "subject": "orders",
        "label": _("Longest time to pay, with retries"),
        "help": _(
            "The longest an unpaid online order can keep its stock, counted "
            "from when it was placed, also when the customer tries to pay "
            "again; after it the customer orders again. From 31 to 1092, "
            "and not less than the time to pay online."
        ),
        "unit": "minutes",
    },
    {
        "name": "ORDER_ONLINE_PAYMENT_GRACE_MINUTES",
        "type": "int",
        "value": 5,
        "validator": "order.setting_validators.validate_grace_minutes_setting",
        "subject": "orders",
        "label": _("Extra wait before canceling an unpaid order"),
        "help": _(
            "How long the store still waits for a payment confirmation "
            "after the time to pay has ended, from 0 to 60. If a payment "
            "arrives after the cancel, you must give the money back."
        ),
        "unit": "minutes",
    },
    {
        "name": "ORDER_AUTO_CANCEL_FAILED_PAYMENT_MINUTES",
        "type": "int",
        "value": 30,
        "validator": "core.setting_validators.validate_whole_from_zero_setting",
        "subject": "orders",
        "label": _("Cancel after a failed payment"),
        "help": _(
            "How long after a failed online payment the order is canceled "
            "and its stock is free again. Until then the customer can try "
            "once more."
        ),
        "unit": "minutes",
    },
    {
        "name": "ORDER_MAX_UNPAID_ONLINE_ORDERS",
        "type": "int",
        "value": 5,
        "validator": "core.setting_validators.validate_whole_from_zero_setting",
        "subject": "orders",
        "label": _("Unpaid online orders per customer"),
        "help": _(
            "How many online orders one customer can have waiting for "
            "payment at the same time, since each one keeps stock. Past it "
            "they must pay or cancel one, or choose another way to pay; 0 "
            "means no limit."
        ),
        "unit": "orders",
        "none": _("No limit"),
    },
    {
        "name": "ORDER_FOLLOW_UP_DAYS",
        "type": "int",
        "value": 7,
        "validator": "core.setting_validators.validate_whole_from_zero_setting",
        "subject": "orders",
        "label": _("Orders that are taking too long"),
        "help": _(
            "After how many days without delivery an order is marked for "
            "follow-up, on the dashboard and in the order list. Unpaid "
            "online orders are left out. With 0 no order is marked for its "
            "days; one whose BOX NOW parcel was canceled, not collected in "
            "time or cannot be found is always marked."
        ),
        "unit": "days",
        "none": _("Off"),
    },
    {
        "name": "CART_ABANDONED_HOURS",
        "type": "int",
        "value": 24,
        "validator": "core.setting_validators.validate_whole_from_one_setting",
        "subject": "orders",
        "label": _("When a cart counts as abandoned"),
        "help": _(
            "After how many hours without a change a cart is listed with "
            "the abandoned carts, in the Carts list. It sends no email and "
            "deletes nothing."
        ),
        "unit": "hours",
    },
    {
        "name": "B2B_INVOICING_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "orders",
        "label": _("Invoice at checkout"),
        "help": _(
            "Lets a customer ask for an invoice instead of a receipt, "
            "giving a VAT number, company name, tax office and activity. "
            "The platform does not issue invoices: you issue them in AADE's "
            "timologio or with your provider. Off, every order gets a "
            "receipt."
        ),
    },
    # ── shipping ──────────────────────────────────────────────────────────
    {
        "name": "DISPATCH_CUTOFF",
        "type": "string",
        "value": "15:00",
        "validator": "tenant.validators.validate_dispatch_cutoff_setting",
        "subject": "shipping",
        "label": _("Last hour for same-day dispatch"),
        "help": _(
            "An order placed before this time on a working day leaves the "
            "same day; a later one leaves the next working day. It sets the "
            "delivery date customers see. Write it like 15:00; empty means "
            "every working-day order leaves that day."
        ),
        "none": _("No last hour"),
    },
    {
        "name": "ACS_DYNAMIC_PRICING_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "shipping",
        "label": _("Live shipping cost from ACS"),
        "help": _(
            "Asks ACS for the shipping cost of each order at checkout. If "
            "ACS does not answer, and while this is off, the customer pays "
            "the cost in your shipping zones."
        ),
    },
    {
        "name": "ACS_SINGLE_DOWNLOAD_MARKS_PRINTED",
        "type": "bool",
        "value": True,
        "subject": "shipping",
        "label": _("A downloaded ACS voucher counts as printed"),
        "help": _(
            "When your team downloads one ACS voucher, it is marked as "
            "printed. Turn it off if you download vouchers first and print "
            "them later: then only printing many labels together marks "
            "them."
        ),
    },
    {
        "name": "BOXNOW_DEFAULT_COMPARTMENT_SIZE",
        "type": "int",
        "value": 1,
        "validator": "shipping_boxnow.packing.validate_default_compartment_size",
        "subject": "shipping",
        "label": _("BOX NOW locker size"),
        "help": _(
            "The locker size booked when no product in the parcel has its "
            "length, width and height. If only some have them, it is the "
            "smallest size that can be booked; if all do, the size comes "
            "from them."
        ),
        "choices": {
            1: _("Small locker"),
            2: _("Medium locker"),
            3: _("Large locker"),
        },
    },
    {
        "name": "RETURN_WINDOW_DAYS",
        "type": "int",
        "value": 0,
        "validator": "tenant.validators.validate_return_window_days_setting",
        "subject": "shipping",
        "label": _("Days to return a product"),
        "help": _(
            "How many days after delivery a customer can return a product, "
            "up to 365; keep it the same as the text of your returns page, "
            "since Google is told this number. More than 14 also lengthens "
            "the legal withdrawal period, only for orders placed from then "
            "on; 0 states no period, and the 14 days of the law still hold."
        ),
        "unit": "days",
        "none": _("Not stated"),
    },
    {
        "name": "RETURN_FEES",
        "type": "string",
        "value": "",
        "validator": "tenant.validators.validate_return_fees_setting",
        "subject": "shipping",
        "label": _("Who pays for a return"),
        "help": _(
            "Who pays the shipping when a product is sent back. Customers "
            "read it in the order emails and Google in your return policy; "
            "keep it the same as the text of your returns page."
        ),
        "choices": {
            "": _("Not stated"),
            "free": _("The store"),
            "customer": _("The customer"),
        },
    },
    # ── business ──────────────────────────────────────────────────────────
    # Invoice seller info — surfaced on the generated PDF via
    # ``order.accounting.invoicing._seller_snapshot``. Defaults land blank so
    # a fresh install doesn't silently ship a plausible-but-wrong
    # legal identity; ops must fill them in via the admin Settings
    # page before issuing the first invoice in production. Keys are
    # documented in ``INVOICE_SELLER_SETTING_KEYS``.
    {
        "name": "INVOICE_SELLER_NAME",
        "type": "string",
        "value": "",
        "subject": "business",
        "label": _("Legal company name"),
        "help": _(
            "The full legal name of your business. It is printed on every "
            "receipt and shown on the store, and the law requires both."
        ),
    },
    {
        "name": "INVOICE_SELLER_DISTINCTIVE_TITLE",
        "type": "string",
        "value": "",
        "subject": "business",
        "label": _("Trading name"),
        "help": _(
            "The name you trade under, if it is not the legal one. Receipts "
            "print it under the legal name and the store shows it in its "
            "place; empty, the legal name is used everywhere."
        ),
    },
    {
        "name": "INVOICE_SELLER_LEGAL_FORM",
        "type": "string",
        "value": "",
        "subject": "business",
        "label": _("Legal form"),
        "help": _(
            "For example sole trader, ΟΕ, ΙΚΕ or ΑΕ. The law requires it on "
            "the store."
        ),
    },
    {
        "name": "INVOICE_SELLER_VAT_ID",
        "type": "string",
        "value": "",
        "subject": "business",
        "label": _("VAT number (ΑΦΜ)"),
        "help": _(
            "The tax number of your business. The law requires it on every "
            "receipt and on the store, and without it no receipt can be "
            "sent to myDATA."
        ),
    },
    {
        "name": "INVOICE_SELLER_TAX_OFFICE",
        "type": "string",
        "value": "",
        "subject": "business",
        "label": _("Tax office (ΔΟΥ)"),
        "help": _(
            "The tax office your business belongs to. The law requires it "
            "on every receipt."
        ),
    },
    {
        "name": "INVOICE_SELLER_REGISTRATION_NUMBER",
        "type": "string",
        "value": "",
        "subject": "business",
        "label": _("Business registry number (ΓΕΜΗ)"),
        "help": _(
            "Your number in the business registry. It is printed on every "
            "receipt, and the law requires it on the store."
        ),
    },
    {
        "name": "INVOICE_SELLER_BUSINESS_ACTIVITY",
        "type": "string",
        "value": "",
        "subject": "business",
        "label": _("Business activity"),
        "help": _(
            "What your business does, as the tax office has it. It is "
            "printed on every receipt."
        ),
    },
    {
        "name": "INVOICE_SELLER_ADDRESS_LINE_1",
        "type": "string",
        "value": "",
        "subject": "business",
        "label": _("Registered address: street and number"),
        "help": _(
            "The street and number of your registered address. It is "
            "printed on every receipt and shown on the store."
        ),
    },
    {
        "name": "INVOICE_SELLER_ADDRESS_LINE_2",
        "type": "string",
        "value": "",
        "subject": "business",
        "label": _("Registered address: floor or building"),
        "help": _(
            "Anything more your registered address needs, such as the "
            "floor. Leave it empty if there is nothing to add."
        ),
    },
    {
        "name": "INVOICE_SELLER_CITY",
        "type": "string",
        "value": "",
        "subject": "business",
        "label": _("Registered address: city"),
        "help": _(
            "The city of your registered address, on the receipts and on "
            "the store."
        ),
    },
    {
        "name": "INVOICE_SELLER_POSTAL_CODE",
        "type": "string",
        "value": "",
        "subject": "business",
        "label": _("Registered address: postcode"),
        "help": _(
            "The postcode of your registered address, on the receipts and "
            "on the store."
        ),
    },
    {
        "name": "INVOICE_SELLER_COUNTRY",
        "type": "string",
        "value": "",
        "subject": "business",
        "label": _("Registered address: country"),
        "help": _(
            "The country of your registered address. Write its two-letter "
            "code, such as GR, and it is shown by name in the reader's "
            "language."
        ),
    },
    {
        "name": "INVOICE_SELLER_PHONE",
        "type": "string",
        "value": "",
        "subject": "business",
        "label": _("Business phone"),
        "help": _(
            "The phone number printed on the receipts and shown on the "
            "store. Empty, none is shown."
        ),
    },
    {
        "name": "INVOICE_SELLER_EMAIL",
        "type": "string",
        "value": "",
        "subject": "business",
        "label": _("Business email"),
        "help": _(
            "The email printed on the receipts and shown to customers on "
            "the store. The law requires one on the store."
        ),
    },
    {
        "name": "INVOICE_SELLER_IN_LIQUIDATION",
        "type": "bool",
        "value": False,
        "subject": "business",
        "label": _("Business in liquidation"),
        "help": _(
            "Turn it on only if your business is being wound up. The store "
            "then says so, as the law requires."
        ),
    },
    {
        "name": "DATA_PROTECTION_OFFICER_CONTACT",
        "type": "string",
        "value": "",
        "subject": "business",
        "label": _("Data protection officer"),
        "help": _(
            "The name and email of your data protection officer, if you "
            "have one. Your privacy policy states them; empty, it says "
            "nothing about one."
        ),
    },
    # ── receipts ──────────────────────────────────────────────────────────
    # myDATA (AADE / IAPR) ERP channel. Retail receipts are issued through a
    # fiscal device (ΦΗΜ) or a licensed provider (ν.4308/2014 art. 12 §8,
    # §10); the ERP channel is only for a business exempt from the ΦΗΜ, so
    # issuing needs both switches below. Credentials come from the AADE
    # developer portal, separate for dev and prod.
    {
        "name": "MYDATA_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "receipts",
        "label": _("Receipts issued by the platform (myDATA)"),
        "help": _(
            "The platform issues your retail receipts and credit documents "
            "and sends them to AADE. This is only for a business exempt "
            "from a fiscal device (ΦΗΜ), so agree it with your accountant "
            "first. The platform does not issue invoices: you issue them in "
            "AADE's timologio or with your provider. Off, you issue "
            "everything yourself."
        ),
    },
    {
        "name": "MYDATA_FHM_EXEMPTION_GROUND",
        "type": "string",
        "value": "",
        "subject": "receipts",
        "label": _("Why you need no fiscal device"),
        "help": _(
            "The legal ground that frees your business from a fiscal device "
            "(ΦΗΜ), with the accountant who confirmed it and the date. "
            "Online sales are not exempt as such. Your accountant must also "
            "confirm that issuing through the platform is still allowed. "
            "While it is empty, no receipt for a real order is issued."
        ),
    },
    {
        "name": "MYDATA_AUTO_SUBMIT",
        "type": "bool",
        "value": False,
        "subject": "receipts",
        "label": _("Issue receipts automatically"),
        "help": _(
            "The receipt is issued by itself when an order ships, or, for a "
            "courier or locker order once the dispatch point is filled in, "
            "when its voucher is created; the credit document is issued "
            "when money goes back. Off, your team issues each one from the "
            "order's page."
        ),
    },
    {
        "name": "MYDATA_ENVIRONMENT",
        "type": "string",
        "value": "dev",
        "subject": "receipts",
        "label": _("Test or real receipts"),
        "help": _(
            "Test sends the receipts to AADE's trial system, where they do "
            "not count for tax. Real sends them as tax documents; each one "
            "needs its own AADE credentials in the Store Profile."
        ),
        "choices": {
            "dev": _("Test"),
            "prod": _("Real"),
        },
    },
    {
        "name": "MYDATA_INVOICE_SERIES_PREFIX",
        "type": "string",
        "value": "GRVP",
        "validator": "order.setting_validators.validate_series_prefix_setting",
        "subject": "receipts",
        "label": _("Series of the receipts"),
        "help": _(
            "The letters before the year in the receipt series, so GRVP "
            "gives GRVP-2026. Up to 45 characters; change it only with your "
            "accountant. The new letters count from the next receipt, and "
            "the numbers go on from where they are."
        ),
    },
    {
        "name": "MYDATA_CREDIT_SERIES_PREFIX",
        "type": "string",
        "value": "GRVC",
        "validator": "order.setting_validators.validate_series_prefix_setting",
        "subject": "receipts",
        "label": _("Series of the credit documents"),
        "help": _(
            "The letters before the year in the series of the credit "
            "documents, so GRVC gives GRVC-2026. Up to 45 characters; "
            "change it only with your accountant."
        ),
    },
    {
        "name": "MYDATA_RETURN_SERIES_PREFIX",
        "type": "string",
        "value": "GRVR",
        "validator": "order.setting_validators.validate_series_prefix_setting",
        "subject": "receipts",
        "label": _("Series of the return receipts"),
        "help": _(
            "The letters before the year in the series of the documents "
            "issued when a parcel comes back undelivered, so GRVR gives "
            "GRVR-2026. Up to 45 characters; change it only with your "
            "accountant."
        ),
    },
    {
        "name": "MYDATA_ISSUER_BRANCH",
        "type": "int",
        "value": 0,
        "validator": "core.setting_validators.validate_whole_from_zero_setting",
        "subject": "receipts",
        "label": _("Branch number at AADE"),
        "help": _(
            "The number AADE has for the branch that issues the receipts. 0 "
            "is the head office; change it only if you issue from another "
            "registered branch."
        ),
        "none": _("Head office"),
    },
    {
        # AADE paymentMethodDetails.type for gift-card-settled amounts.
        # No dedicated voucher code exists — accountant's choice:
        # 3 = Μετρητά (default), 5 = Επί πιστώσει.
        "name": "MYDATA_GIFT_CARD_PAYMENT_TYPE",
        "type": "int",
        "value": 3,
        "subject": "receipts",
        "label": _("How AADE is told of gift card payments"),
        "help": _(
            "AADE has no payment type for gift cards, so the amount paid "
            "with one is declared as the type chosen here. Ask your "
            "accountant which one is right for you."
        ),
        "choices": {
            1: _("Business payment account in Greece"),
            2: _("Business payment account abroad"),
            3: _("Cash"),
            4: _("Cheque"),
            5: _("On credit"),
            6: _("Web banking"),
            7: _("Card (POS or e-POS)"),
        },
    },
    # The dispatch point (Τόπος Φόρτωσης) a courier or locker order's
    # receipt declares as its loading address: the receipt with movement
    # indication (Α.1123/2024 Annex ΙΙ §7.3, order.accounting.movement).
    {
        "name": "MYDATA_LOADING_STREET",
        "type": "string",
        "value": "",
        "validator": "order.setting_validators.validate_loading_text_setting",
        "subject": "receipts",
        "label": _("Dispatch point: street"),
        "help": _(
            "The street your parcels leave from. When street, number, "
            "postcode and city are all filled in, the receipt of a courier "
            "or locker order is issued before the parcel is collected and "
            "declares the movement of the goods; until then it is issued "
            "when the order ships."
        ),
    },
    {
        "name": "MYDATA_LOADING_NUMBER",
        "type": "string",
        "value": "",
        "validator": "order.setting_validators.validate_loading_text_setting",
        "subject": "receipts",
        "label": _("Dispatch point: street number"),
        "help": _(
            "The street number of the place your parcels leave from. AADE "
            "requires it together with the street, postcode and city."
        ),
    },
    {
        "name": "MYDATA_LOADING_POSTAL_CODE",
        "type": "string",
        "value": "",
        "validator": "order.setting_validators.validate_loading_postal_code_setting",
        "subject": "receipts",
        "label": _("Dispatch point: postcode"),
        "help": _(
            "The Greek postcode of the place your parcels leave from. AADE "
            "requires it together with the street, number and city."
        ),
    },
    {
        "name": "MYDATA_LOADING_CITY",
        "type": "string",
        "value": "",
        "validator": "order.setting_validators.validate_loading_text_setting",
        "subject": "receipts",
        "label": _("Dispatch point: city"),
        "help": _(
            "The city your parcels leave from. AADE requires it together "
            "with the street, number and postcode."
        ),
    },
    # ── promotions ────────────────────────────────────────────────────────
    {
        "name": "PROMOTIONS_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "promotions",
        "label": _("Promotions and coupons"),
        "help": _(
            "Applies your promotions and lets customers use coupon codes. "
            "Off, no promotion lowers a price and codes are refused; your "
            "plan must include them too."
        ),
    },
    {
        "name": "CHECKOUT_OFFER_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "promotions",
        "label": _("One more product at checkout"),
        "help": _(
            "Offers one more product at checkout, at the price of a “buy X, "
            "get Y” promotion the cart already meets. It is added only if "
            "the customer presses the button, and works only while "
            "promotions are on."
        ),
    },
    {
        "name": "GIFT_CARDS_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "promotions",
        "label": _("Gift cards"),
        "help": _(
            "Lets customers buy gift cards and pay with them. Off, they can "
            "do neither and no card expires meanwhile; your plan must "
            "include them too."
        ),
    },
    {
        "name": "GIFT_CARD_MIN_AMOUNT",
        "type": "decimal",
        "value": 10.00,
        "validator": "core.setting_validators.validate_amount_above_zero_setting",
        "subject": "promotions",
        "label": _("Smallest gift card"),
        "help": _(
            "The smallest amount a customer can put on a gift card they buy."
        ),
        "unit": "money",
    },
    {
        "name": "GIFT_CARD_MAX_AMOUNT",
        "type": "decimal",
        "value": 500.00,
        "validator": "core.setting_validators.validate_amount_above_zero_setting",
        "subject": "promotions",
        "label": _("Largest gift card"),
        "help": _(
            "The largest amount a customer can put on a gift card they buy."
        ),
        "unit": "money",
    },
    {
        "name": "GIFT_CARD_VALIDITY_DAYS",
        "type": "int",
        "value": 1825,
        "validator": "core.setting_validators.validate_whole_from_zero_setting",
        "subject": "promotions",
        "label": _("How long a gift card lasts"),
        "help": _(
            "After how many days a new gift card expires; cards already "
            "issued keep their date. 1825 days are five years; 0 means it "
            "never expires."
        ),
        "unit": "days",
        "none": _("Never expires"),
    },
    {
        # Days before expiry to email gift-card recipients a reminder;
        # 0 disables reminders.
        "name": "GIFT_CARD_EXPIRY_REMINDER_DAYS",
        "type": "int",
        "value": 30,
        "validator": "core.setting_validators.validate_whole_from_zero_setting",
        "subject": "promotions",
        "label": _("Reminder before a gift card expires"),
        "help": _(
            "How many days before a gift card expires its holder gets one "
            "email about it. 0 sends none."
        ),
        "unit": "days",
        "none": _("No reminder"),
    },
    {
        "name": "GIFT_CARD_STAFF_ISSUE_LIMIT",
        "type": "decimal",
        "value": 500,
        "validator": "core.setting_validators.validate_amount_from_zero_setting",
        "subject": "promotions",
        "label": _("Gift card limit per step, for your team"),
        "help": _(
            "The most a member of your team can put on a gift card in one "
            "step, on a new card or an existing one. Above it only the "
            "owner can, and the card's history notes it; 0 means no limit."
        ),
        "unit": "money",
        "none": _("No limit"),
    },
    {
        "name": "GIFT_CARD_STAFF_DAILY_LIMIT",
        "type": "decimal",
        "value": 1000,
        "validator": "core.setting_validators.validate_amount_from_zero_setting",
        "subject": "promotions",
        "label": _("Gift card limit per day, for your team"),
        "help": _(
            "The most one member of your team can put on gift cards within "
            "24 hours, all together. Above it only the owner can, and the "
            "card's history notes it; 0 means no limit."
        ),
        "unit": "money",
        "none": _("No limit"),
    },
    # ── loyalty ───────────────────────────────────────────────────────────
    {
        "name": "LOYALTY_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "loyalty",
        "label": _("Loyalty points"),
        "help": _(
            "Customers with an account earn points when an order is "
            "completed and spend them on the next. Off, nobody earns or "
            "spends and no points expire meanwhile; your plan must include "
            "it too."
        ),
    },
    {
        "name": "LOYALTY_POINTS_FACTOR",
        "type": "decimal",
        "value": 1.0,
        "validator": "core.setting_validators.validate_amount_from_zero_setting",
        "subject": "loyalty",
        "label": _("Points per euro spent"),
        "help": _(
            "How many points each euro of a product gives; 2 gives twice as "
            "many as 1. A change counts for orders completed from then on."
        ),
        "unit": "points",
    },
    {
        "name": "LOYALTY_PRICE_BASIS",
        "type": "string",
        "value": "final_price",
        "subject": "loyalty",
        "label": _("Which price earns points"),
        "help": _(
            "The price the points are counted on, with or without VAT and "
            "with or without the product's discount."
        ),
        "choices": {
            "price_excl_vat_no_discount": _(
                "Price excluding VAT, without discount"
            ),
            "price_excl_vat_with_discount": _("Discounted price excluding VAT"),
            "price_incl_vat_no_discount": _("Price with VAT, without discount"),
            "final_price": _("Final sale price (with VAT and discount)"),
        },
    },
    {
        "name": "LOYALTY_REDEMPTION_RATIO_EUR",
        "type": "decimal",
        "value": 100.0,
        "validator": "loyalty.setting_validators.validate_redemption_ratio_setting",
        "subject": "loyalty",
        "label": _("Points for one euro off"),
        "help": _(
            "How many points a customer spends to take one euro off an "
            "order. A higher number makes points worth less, also those "
            "customers already have."
        ),
        "unit": "points",
    },
    {
        "name": "LOYALTY_POINTS_EXPIRATION_DAYS",
        "type": "int",
        "value": 0,
        "validator": "core.setting_validators.validate_whole_from_zero_setting",
        "subject": "loyalty",
        "label": _("When points expire"),
        "help": _(
            "After how many days points earned from an order expire; 0 "
            "means never. A lower number can expire points customers "
            "already have, the next night."
        ),
        "unit": "days",
        "none": _("Never"),
    },
    {
        "name": "LOYALTY_REFUND_ALLOWS_NEGATIVE_BALANCE",
        "type": "bool",
        "value": True,
        "subject": "loyalty",
        "label": _("Take back points already spent"),
        "help": _(
            "When an order is canceled or refunded, all its points are "
            "taken back, even if the customer has spent them: the balance "
            "goes below zero, later orders make it up, and the customer "
            "spends no points until it is above zero. Off, it stops at zero "
            "and you bear the points already spent."
        ),
    },
    {
        "name": "LOYALTY_TIER_MULTIPLIER_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "loyalty",
        "label": _("Higher tiers earn more points"),
        "help": _(
            "Multiplies the points of an order by the number you set on the "
            "customer's loyalty tier. Off, every tier earns the same."
        ),
    },
    {
        "name": "LOYALTY_XP_PER_LEVEL",
        "type": "int",
        "value": 1000,
        "validator": "loyalty.setting_validators.validate_xp_per_level_setting",
        "subject": "loyalty",
        "label": _("Points for each level"),
        "help": _(
            "How many points a customer earns from orders to go up one "
            "level; the levels decide the tier. Changing it changes the "
            "level of every customer; spending points never lowers one."
        ),
        "unit": "points",
    },
    {
        "name": "LOYALTY_NEW_CUSTOMER_BONUS_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "loyalty",
        "label": _("Welcome points"),
        "help": _(
            "Gives extra points to a customer whose first order is "
            "completed. The setting “How many welcome points” says how "
            "many."
        ),
    },
    {
        "name": "LOYALTY_NEW_CUSTOMER_BONUS_POINTS",
        "type": "int",
        "value": 100,
        "validator": "core.setting_validators.validate_whole_from_zero_setting",
        "subject": "loyalty",
        "label": _("How many welcome points"),
        "help": _(
            "The extra points for the first completed order. They count "
            "only while welcome points are on."
        ),
        "unit": "points",
    },
    {
        "name": "LOYALTY_REFERRAL_FRIEND_POINTS",
        "type": "int",
        "value": 0,
        "validator": "loyalty.setting_validators.validate_referral_setting",
        "subject": "loyalty",
        "label": _("Invite a friend: the friend's points"),
        "help": _(
            "The points an invited friend earns when their first order is "
            "completed. 0 turns invitations off for both sides: the store "
            "remembers who invited a visitor before they accept cookies, "
            "which is allowed only for a reward the visitor gets too."
        ),
        "unit": "points",
        "none": _("Off"),
    },
    {
        "name": "LOYALTY_REFERRAL_REFERRER_POINTS",
        "type": "int",
        "value": 0,
        "validator": "loyalty.setting_validators.validate_referral_setting",
        "subject": "loyalty",
        "label": _("Invite a friend: the customer's points"),
        "help": _(
            "The points a customer earns when a friend they invited "
            "completes a first order. They are given only while the "
            "friend's points are above 0."
        ),
        "unit": "points",
        "none": _("No points"),
    },
    {
        # What bounds invented accounts, with the checks of
        # ``loyalty.referrals._refusal``: a new email address costs nothing.
        "name": "LOYALTY_REFERRAL_MAX_FRIENDS",
        "type": "int",
        "value": 20,
        "validator": "loyalty.setting_validators.validate_referral_setting",
        "subject": "loyalty",
        "label": _("Invite a friend: friends per customer"),
        "help": _(
            "For how many friends one customer is rewarded. After that the "
            "friends still earn their own points and the customer earns no "
            "more. Nobody is rewarded when the friend's order goes to an "
            "address the customer uses, or to one a rewarded friend's order "
            "already went to. A friend whose order was refunded in full "
            "stops counting once all the points came back."
        ),
        "unit": "friends",
    },
    {
        "name": "LOYALTY_STREAK_POINTS",
        "type": "int",
        "value": 0,
        "validator": "loyalty.setting_validators.validate_referral_setting",
        "subject": "loyalty",
        "label": _("Points for daily reading"),
        "help": _(
            "A customer with a verified email earns these points for each "
            "completed reading streak. Keep the reward small because the "
            "browser reports the read. Before turning it on, publish the "
            "rules in your loyalty terms and, if you wrote your own "
            "privacy policy, add the section its page offers."
        ),
        "unit": "points",
        "none": _("Off"),
    },
    {
        "name": "LOYALTY_STREAK_DAYS",
        "type": "int",
        "value": 7,
        "validator": "loyalty.setting_validators.validate_streak_days",
        "subject": "loyalty",
        "label": _("Reading days for a reward"),
        "help": format_lazy(
            _(
                "How many days a customer must read to earn the points, "
                "from 1 to {max}. Each day counts once. Changes apply on "
                "the next reading day."
            ),
            max=_STREAK_MAX_DAYS,
        ),
        "unit": "days",
    },
    {
        "name": "LOYALTY_STREAK_GRACE_DAYS",
        "type": "int",
        "value": 1,
        "validator": "loyalty.setting_validators.validate_streak_grace",
        "subject": "loyalty",
        "label": _("Days a reader can miss"),
        "help": format_lazy(
            _(
                "How many days a customer can miss in each streak without "
                "starting again, from 0 to {max}. Missed days do not count "
                "towards the reward."
            ),
            max=_STREAK_MAX_GRACE_DAYS,
        ),
        "unit": "days",
    },
    {
        "name": "LOYALTY_STREAK_BADGE_EL",
        "type": "string",
        "value": "Διαβάζω καθημερινά",
        "subject": "loyalty",
        "label": _("Reading badge in Greek"),
        "help": _(
            "Shown beside comments while the customer keeps reading, also "
            "after a completed streak, and wants the badge. Leave blank to "
            "hide it."
        ),
    },
    {
        "name": "LOYALTY_STREAK_BADGE_EN",
        "type": "string",
        "value": "Daily reader",
        "subject": "loyalty",
        "label": _("Reading badge in English"),
        "help": _(
            "Shown beside comments while the customer keeps reading, also "
            "after a completed streak, and wants the badge. Leave blank to "
            "hide it."
        ),
    },
    {
        "name": "LOYALTY_QUIZ_POINTS",
        "type": "int",
        "value": 0,
        "validator": "loyalty.setting_validators.validate_referral_setting",
        "subject": "loyalty",
        "label": _("Points for a blog quiz"),
        "help": _(
            "The points a customer with a confirmed email earns for "
            "finishing the quiz of an article, once for each. Before "
            "turning it on, name the quiz in your loyalty terms and, if you "
            "wrote your own privacy policy, add the section its page "
            "offers; 0 gives none."
        ),
        "unit": "points",
        "none": _("No points"),
    },
    {
        "name": "LOYALTY_QUIZ_DAILY_LIMIT",
        "type": "int",
        "value": 1,
        "validator": "loyalty.setting_validators.validate_referral_setting",
        "subject": "loyalty",
        "label": _("Quizzes rewarded per day"),
        "help": _(
            "For how many quizzes one customer earns points in a day. 0 "
            "rewards none."
        ),
        "unit": "quizzes",
        "none": _("None"),
    },
    # ── wholesale ─────────────────────────────────────────────────────────
    # Wholesale program (business profiles, customer groups, price
    # lists). Merchant runtime half of the two-tier gate — the plan
    # half is Tenant.b2b_enabled. Ships dark.
    {
        "name": "B2B_WHOLESALE_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "wholesale",
        "label": _("Wholesale prices"),
        "help": _(
            "Business customers you have approved buy at the prices of "
            "their customer group. Off, everybody pays the retail price; "
            "your plan must include it too."
        ),
    },
    # Whether promotions/coupons stack ON TOP of wholesale prices.
    # Off by default: wholesale is already a negotiated price, and
    # stacking retail promos on it double-discounts silently.
    {
        "name": "B2B_ALLOW_PROMOTIONS",
        "type": "bool",
        "value": False,
        "subject": "wholesale",
        "label": _("Promotions on wholesale prices"),
        "help": _(
            "Promotions and coupons also lower wholesale prices. Off, a "
            "cart with wholesale prices gets no promotion and no coupon."
        ),
    },
    # Whether wholesale-priced orders take part in the loyalty program
    # — BOTH earning and redeeming. Off by default: the points basis is
    # the RETAIL price, so a negotiated price would earn full
    # retail-basis points and redeem them for a further discount on
    # already-discounted prices — a retail program subsidizing
    # wholesale. One switch, so the two halves can never disagree.
    {
        "name": "B2B_LOYALTY_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "wholesale",
        "label": _("Loyalty points on wholesale orders"),
        "help": _(
            "Wholesale orders earn and spend loyalty points. The points are "
            "counted on the retail price, so a wholesale customer earns "
            "more than they paid for."
        ),
    },
    # ── emails ────────────────────────────────────────────────────────────
    {
        "name": "CHECKOUT_ABANDONMENT_REMINDER_HOURS",
        "type": "json",
        "value": [],
        "validator": "cart.setting_validators.validate_reminder_hours_setting",
        "subject": "emails",
        "label": _("Reminders for an unfinished order"),
        "help": _(
            "How many hours after leaving the checkout a shopper gets an "
            "email about their cart (abandoned carts): [1, 24] sends one "
            "after an hour and one after a day, and [] sends none. Up to "
            "five numbers from 1 to 168, each larger than the one before. "
            "Only past customers and guests who asked for it get them, "
            "never somebody who opted out of marketing email. A guest is "
            "first sent an email that says so, and the first reminder waits "
            "about 12 hours after it; a reminder you add later does not "
            "reach a guest already told."
        ),
        "unit": "hours",
        "none": _("Off"),
        "example": "[1, 24]",
    },
    {
        "name": "REVIEW_REQUEST_DELAY_DAYS",
        "type": "int",
        "value": 0,
        "validator": "order.setting_validators.validate_review_request_delay_days_setting",
        "subject": "emails",
        "label": _("Email that asks for a review"),
        "help": _(
            "How many days after delivery a customer gets one email asking "
            "them to review what they bought, up to 365. 0 sends none; "
            "customers who opted out of marketing email never get it, and "
            "nobody does while product reviews are off."
        ),
        "unit": "days",
        "none": _("Off"),
    },
    {
        "name": "INACTIVE_USER_THRESHOLD_DAYS",
        "type": "int",
        "value": 60,
        "validator": "core.setting_validators.validate_whole_from_one_setting",
        "subject": "emails",
        "label": _("“We miss you” email: after how long"),
        "help": _(
            "After how many days without signing in a customer who has "
            "bought from you gets the “We miss you” email. A lower number "
            "writes to more customers; the email itself is turned off in "
            "Emails."
        ),
        "unit": "days",
    },
    {
        "name": "REENGAGEMENT_EMAIL_COOLDOWN_DAYS",
        "type": "int",
        "value": 90,
        "validator": "core.setting_validators.validate_whole_from_zero_setting",
        "subject": "emails",
        "label": _("“We miss you” email: days between two"),
        "help": _(
            "At least how many days pass before the same customer gets this "
            "email again."
        ),
        "unit": "days",
    },
    {
        "name": "REENGAGEMENT_EMAIL_MAX_COUNT",
        "type": "int",
        "value": 3,
        "validator": "core.setting_validators.validate_whole_from_zero_setting",
        "subject": "emails",
        "label": _("“We miss you” email: how many in all"),
        "help": _(
            "The most of these emails one customer ever gets. 0 sends none."
        ),
        "unit": "emails",
        "none": _("None"),
    },
    {
        "name": "NEWSLETTER_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "emails",
        "label": _("Newsletter"),
        "help": _(
            "The newsletter sign-up on the store and the subscriptions page "
            "in the customer's account. Off, both are hidden and no "
            "campaign is sent; the unsubscribe links in emails already sent "
            "keep working."
        ),
    },
    {
        # A whole number of 0 or more, as the log's days are.
        "name": "NEWSLETTER_DAILY_LIMIT",
        "type": "int",
        "value": 50,
        "validator": "emails.log.validate_retention_days_setting",
        "subject": "emails",
        "label": _("Newsletter emails per day"),
        "help": _(
            "The most newsletter emails the store sends in a day; a larger "
            "campaign goes on the next day at 10:00. 50 leaves room for "
            "order emails on the free email plan of 100 a day; 0 means no "
            "limit, only for a paid plan."
        ),
        "unit": "emails",
        "none": _("No limit"),
    },
    # ── blog ──────────────────────────────────────────────────────────────
    {
        "name": "BLOG_COMMENTS_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "blog",
        "label": _("Comments on articles"),
        "help": _(
            "Signed-in customers can comment on articles and like comments. "
            "Off, comments are hidden; the ones you have are kept."
        ),
    },
    {
        "name": "BLOG_COMMENTS_MODERATION_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "blog",
        "label": _("Approve comments first"),
        "help": _(
            "A new comment, or an approved one its writer changes, waits "
            "until your team approves it. Comments already published stay, "
            "and turning this off does not publish the ones that wait."
        ),
    },
    {
        "name": "BLOG_COVER_CROP_POSITION",
        "type": "string",
        "value": "attention",
        "validator": "tenant.validators.validate_blog_cover_crop_position_setting",
        "subject": "blog",
        "label": _("How cover pictures are cropped"),
        "help": _(
            "Which part of an article's picture stays when it is cropped to "
            "fit. It counts for every article and can take a few minutes to "
            "show."
        ),
        "choices": {
            "attention": _("What catches the eye"),
            "center": _("The middle"),
            "entropy": _("The most detailed part"),
        },
    },
    {
        "name": "BLOG_FAQ_FIRST_OPEN_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "blog",
        "label": _("First FAQ answer open"),
        "help": _(
            "When an article opens, the first answer of its first FAQ block "
            "is already open. The others stay closed."
        ),
    },
    {
        "name": "BLOG_READING_AIDS_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "blog",
        "label": _("Reading progress and back to top"),
        "help": _(
            "Shows on every article a bar with how much has been read, and "
            "a button back to the top."
        ),
    },
    {
        "name": "BLOG_LISTEN_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "blog",
        "label": _("Listen to an article"),
        "help": _(
            "Adds a button that reads the article aloud with the voice of "
            "the reader's own phone or browser."
        ),
    },
    {
        "name": "NEWS_SITEMAP_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "blog",
        "label": _("Google News list"),
        "help": _(
            "Gives Google News a list of your latest articles, at "
            "/news-sitemap.xml. Turn it on only if you publish news often; "
            "it works only while your store has the blog."
        ),
    },
    # ── ai ────────────────────────────────────────────────────────────────
    {
        "name": "AGENT_COMMERCE_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "ai",
        "label": _("Sales through AI assistants"),
        "help": _(
            "Lets AI shopping assistants see your products and place orders "
            "for a customer. Off, the store's own chat assistant and the "
            "product lists for Google, Meta and TikTok stop too; your plan "
            "must include it."
        ),
    },
    {
        "name": "AGENT_HOSTED_PAYMENT_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "ai",
        "label": _("Online payment through AI assistants"),
        "help": _(
            "An AI assistant can place an order that is paid online: the "
            "customer pays on the payment company's own page. Off, it can "
            "order only with the other ways to pay, such as cash on "
            "delivery."
        ),
    },
    {
        "name": "CHAT_WIDGET_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "ai",
        "label": _("Chat assistant on the store"),
        "help": _(
            "The button that opens the AI assistant, which helps visitors "
            "find products. It appears only while sales through AI "
            "assistants are on."
        ),
    },
    {
        "name": "CHAT_BRAND_GUIDE_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "ai",
        "label": _("Brand guide in the chat assistant"),
        "help": _(
            "The chat assistant follows your brand guide: Form of address, "
            "Never translate, and for each language your store serves, About "
            "the store, Tone of voice and Copy examples. What to avoid is not "
            "sent to it, so it may still use those words; shoppers may see "
            "the rest in answers. Needs a saved brand guide and the chat "
            "assistant on, and uses a little more of your store's AI budget "
            "in every answer."
        ),
    },
    {
        "name": "STAFF_AI_ACCESS_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "ai",
        "label": _("Your team's own AI apps"),
        "help": _(
            "Members of your team can connect an AI app such as Claude or "
            "ChatGPT to the store, each with what their role allows: "
            "orders, products, customers, reviews, messages and, by role, "
            "sales and profit. What the app reads goes to the company "
            "behind it; off, every connected app is refused at its next "
            "request."
        ),
    },
    {
        "name": "AGENT_PROPOSAL_TTL_MINUTES",
        "type": "int",
        "value": 60,
        "validator": "agent.actions.proposals.validate_proposal_ttl_minutes_setting",
        "subject": "ai",
        "label": _("Time to confirm a change by AI"),
        "help": _(
            "How long a change proposed by a team member's AI app waits for "
            "somebody to confirm it in AI Changes. From 10 to 10080, which "
            "is a week; then it expires and the app must ask again."
        ),
        "unit": "minutes",
    },
    # ── marketing ─────────────────────────────────────────────────────────
    {
        "name": "PRODUCT_FEEDS_ENABLED",
        "type": "bool",
        "value": True,
        "subject": "marketing",
        "label": _("Product lists for Google, Meta and TikTok"),
        "help": _(
            "Gives these services an up-to-date list of your products, for "
            "ads and shopping results. Off, they can no longer read it; it "
            "works only while sales through AI assistants are on."
        ),
    },
    {
        "name": "INDEXNOW_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "marketing",
        "label": _("Tell search engines about changes"),
        "help": _(
            "Every half hour the store tells Bing, Yandex and others which "
            "products, articles and pages were added, changed or removed, "
            "so they visit sooner. Google does not take part."
        ),
    },
    {
        "name": "META_CAPI_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "marketing",
        "label": _("Report to Meta from the store"),
        "help": _(
            "Purchases, carts and product views are also sent to Meta by "
            "the store itself, so an ad blocker does not lose them. Only "
            "for customers who accepted advertising cookies, and only with "
            "the Meta pixel and access token in the Store Profile."
        ),
    },
    {
        "name": "GA4_MEASUREMENT_PROTOCOL_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "marketing",
        "label": _("Report purchases to Google Analytics from the store"),
        "help": _(
            "Each paid order is also reported by the store itself, so an ad "
            "blocker or a closed tab does not lose it. Only for customers "
            "who accepted analytics cookies, and only with the measurement "
            "ID and API secret in the Store Profile."
        ),
    },
    {
        "name": "GOOGLE_ADS_SERVER_PURCHASES_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "marketing",
        "label": _("Report purchases to Google Ads from the store"),
        "help": _(
            "Each paid order is also reported by the store itself, so an ad "
            "blocker or a closed tab does not lose it. Only for customers "
            "who accepted advertising cookies. First add the email shown in "
            "the Store Profile as a user of your Google Ads account, and "
            "wait until the platform has linked it."
        ),
    },
    # ── data ──────────────────────────────────────────────────────────────
    {
        "name": "CONTACT_RETENTION_DAYS",
        "type": "int",
        "value": 365,
        "validator": "core.setting_validators.validate_whole_from_zero_setting",
        "subject": "data",
        "label": _("Keep contact messages and feedback"),
        "help": _(
            "After how many days a contact message or feedback is deleted "
            "for good, with its files. A lower number deletes the older "
            "ones the next night; 0 keeps them for ever. The copy that "
            "arrived in your own inbox is not deleted."
        ),
        "unit": "days",
        "none": _("For ever"),
    },
    {
        "name": "CONTACT_ATTACHMENTS_RETENTION_DAYS",
        "type": "int",
        "value": 90,
        "validator": "core.setting_validators.validate_whole_from_zero_setting",
        "subject": "data",
        "label": _("Keep the files of contact messages"),
        "help": _(
            "After how many days a file sent with a contact message is "
            "deleted for good, while the message and the file's name stay. "
            "A lower number deletes the older ones the next night, so raise "
            "it if you must keep such files longer; 0 keeps them as long as "
            "their message."
        ),
        "unit": "days",
        "none": _("As long as the message"),
    },
    {
        "name": "FORM_ANSWERS_RETENTION_DAYS",
        "type": "int",
        "value": 365,
        "validator": "core.setting_validators.validate_whole_from_zero_setting",
        "subject": "data",
        "label": _("Keep the answers to your forms"),
        "help": _(
            "After how many days an answer to a form you made in the Page "
            "Builder is deleted for good, handled or not. A lower number "
            "deletes the older ones the next night; 0 keeps them for ever, "
            "though the law lets you keep personal data only as long as you "
            "need it. Suspected spam that nobody marks as handled is "
            "deleted after 30 days at the latest. The form and your privacy "
            "policy tell visitors the number set here. The copy that arrived in your own inbox is not deleted."
        ),
        "unit": "days",
        "none": _("For ever"),
    },
    {
        "name": "EMAIL_LOG_RETENTION_DAYS",
        "type": "int",
        "value": 90,
        "validator": "emails.log.validate_retention_days_setting",
        "subject": "data",
        "label": _("Keep the email log"),
        "help": _(
            "After how many days a line of the email log is deleted for "
            "good. It says which email went to whom, with a masked address "
            "and never the text of the email. A lower number deletes the "
            "older ones the next night; 0 keeps the log for ever. Keep at "
            "least 30, or an address can get more reminders than it should."
        ),
        "unit": "days",
        "none": _("For ever"),
    },
    {
        "name": "ADMIN_LOG_RETENTION_DAYS",
        "type": "int",
        "value": 730,
        "validator": "core.setting_validators.validate_whole_from_zero_setting",
        "subject": "data",
        "label": _("Keep the history of your team's changes"),
        "help": _(
            "After how many days the record of who added, changed or "
            "deleted what is deleted for good, with the changes made by AI "
            "apps. A lower number deletes the older ones the next night; 0 "
            "keeps the record for ever."
        ),
        "unit": "days",
        "none": _("For ever"),
    },
    {
        "name": "OLD_GUEST_CART_CLEANUP_DAYS",
        "type": "int",
        "value": 30,
        "validator": "core.setting_validators.validate_whole_from_one_setting",
        "subject": "data",
        "label": _("Keep the carts of guests"),
        "help": _(
            "After how many days without a change the cart of a visitor "
            "without an account is deleted. At least 1. While checkout "
            "reminders are on, your privacy policy states this number."
        ),
        "unit": "days",
    },
    {
        "name": "UNREFERENCED_FILES_DELETE_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "data",
        "label": _("Delete pictures nothing uses"),
        "help": _(
            "Once a week, deletes the uploaded pictures that nothing has "
            "used for 60 days; they cannot be brought back. A picture in "
            "the image library, in a text, or in a page or an older version "
            "of it counts as used. The 60 days count while this is off too, "
            "so the first check can delete at once. Off, nothing is "
            "deleted."
        ),
    },
    # ── platform ──────────────────────────────────────────────────────────
    {
        "name": "ABANDONED_CART_CLEANUP_DAYS",
        "type": "int",
        "value": 7,
        "validator": "core.setting_validators.validate_whole_from_one_setting",
        "subject": "platform",
        "label": _("Clean up empty guest carts"),
        "help": _(
            "After how many days without a change an empty guest cart is "
            "deleted, at least 1. Nobody sees a difference: it only keeps "
            "the table small."
        ),
        "unit": "days",
    },
    {
        "name": "SEARCH_MAX_LIMIT",
        "type": "int",
        "value": 100,
        "validator": "core.setting_validators.validate_whole_from_one_setting",
        "subject": "platform",
        "label": _("Most results of one search"),
        "help": _(
            "The most results one search request can ask for. A higher "
            "number lets a single request load the search server more."
        ),
    },
    {
        "name": "ORDER_UNPAID_ONLINE_ALERT_THRESHOLD",
        "type": "int",
        "value": 25,
        "validator": "core.setting_validators.validate_whole_from_zero_setting",
        "subject": "platform",
        "label": _("Alert for many unpaid orders"),
        "help": _(
            "How many online orders waiting for payment at once alert the "
            "platform's team. 0 turns the alert off; the store itself is "
            "not told."
        ),
        "unit": "orders",
        "none": _("Off"),
    },
    {
        "name": "MYDATA_REQUEST_TIMEOUT_SECONDS",
        "type": "int",
        "value": 30,
        "validator": "order.setting_validators.validate_request_timeout_setting",
        "subject": "platform",
        "label": _("Wait for an answer from AADE"),
        "help": _(
            "How long the store waits for AADE to answer, from 1 to 120."
        ),
        "unit": "seconds",
    },
    {
        "name": "LOYALTY_REDEMPTION_RATIO_USD",
        "type": "decimal",
        "value": 100.0,
        "validator": "loyalty.setting_validators.validate_redemption_ratio_setting",
        "subject": "platform",
        "label": _("Points for one dollar off"),
        "help": _(
            "How many points take one dollar off an order in dollars. Every "
            "store sells in euros, so it changes nothing today."
        ),
        "unit": "points",
    },
    {
        "name": "DEMO_ACCOUNT_ENABLED",
        "type": "bool",
        "value": False,
        "subject": "platform",
        "label": _("Demo account on the sign-in page"),
        "help": _(
            "Shows every visitor the email and password of the demo "
            "accounts below. Only for a demo store."
        ),
    },
    {
        "name": "DEMO_ACCOUNT_EMAIL",
        "type": "string",
        "value": "",
        "subject": "platform",
        "label": _("Demo account: email"),
        "help": _(
            "The email of the shared demo account, public while the demo "
            "account is on. Empty, it is not shown."
        ),
    },
    {
        "name": "DEMO_ACCOUNT_PASSWORD",
        "type": "string",
        "value": "",
        "subject": "platform",
        "label": _("Demo account: password"),
        "help": _(
            "The password of the shared demo account, public while the demo "
            "account is on. Never the password of a real customer or team "
            "member."
        ),
    },
    {
        "name": "DEMO_ACCOUNT_B2B_EMAIL",
        "type": "string",
        "value": "",
        "subject": "platform",
        "label": _("Wholesale demo account: email"),
        "help": _(
            "The email of a second demo account that shows wholesale "
            "prices, public while the demo account is on. Empty, only the "
            "first one is shown."
        ),
    },
    {
        "name": "DEMO_ACCOUNT_B2B_PASSWORD",
        "type": "string",
        "value": "",
        "subject": "platform",
        "label": _("Wholesale demo account: password"),
        "help": _(
            "The password of the wholesale demo account, public while the "
            "demo account is on. Never the password of a real customer or "
            "team member."
        ),
    },
]
