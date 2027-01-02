# Page builder: the forms a store makes

A store builds its own forms as elements of a page, and Django checks and keeps what visitors
send. Read this before changing the form blocks, the answer endpoint, or what is kept and shown of
an answer.

- A form's fields, rules and texts are settings in the page's document, and nowhere else.
- The storefront draws the form.
- Django checks an answer against the form **as it was published**, then keeps it.
- This page is the contract with the storefront.

| File | What it does |
|---|---|
| `src/builder/forms.py` | Reads a form out of a document, and says what stops its release |
| `src/builder/published.py` | `released_document`: a version as visitors were served it |
| `src/forms/answering.py` | The only writer of an answer |
| `src/forms/values.py` | One check per field type |
| `src/forms/views.py`, `src/forms/serializers.py`, `src/forms/errors.py` | The endpoint, its request shape and its refusals |
| `src/forms/throttles.py` | The limits per visitor |
| `src/forms/emails.py`, `src/forms/tasks.py` | The emails, and the nightly purge |
| `src/forms/admin.py`, `src/forms/privacy.py` | The store's list, and a customer's export and erasure |

The code wins over this page.

## The blocks and settings Django reads

- Django reads only the settings in the two tables below. Everything else about a field (look,
  icon, `placeholder`, `step`, `description`) is the storefront's, and Django ignores it.
- The storefront may offer fewer fields and settings. Only `name`, `purpose`, `label` and
  `required` must be there.
- A setting it does offer keeps its name and type. `purpose` and every `label` are translatable.
- `tests/unit/builder/test_forms_contract.py` holds the pinned catalogues to this table.
  `CONTRACT` in `tests/utils/builder_forms.py` is the same table as data.

| Block | Setting | Meaning |
|---|---|---|
| `form` | `name` | What the store's team calls the form. Needed to publish |
| | `purpose` | What the visitor is told the answers are for. Needed to publish |
| | `disabled` | The form shows and takes no answer |
| every field | `label` | The question. Needed to publish, because an answer is read by it |
| | `required` | It cannot be left empty. A `checkbox`, `switch` or `toggle` must be ticked |
| | `disabled`, and `readonly` where the component has it | The visitor cannot fill it in, so it is not asked and takes no answer |
| an option (each child block of a choice field, of any type) | `label` | The words. Needed to publish |
| | `disabled` | It cannot be chosen |

- A block hidden in the editor (`disabled` beside `settings`) hides itself and all it holds.
- A field may sit at any depth below its form, such as in columns or a card.
- The catalogue's `children.allowed` must refuse a field outside a form, and a form inside a form.
- A block that needs a store feature (`feature`) must not be able to hold a form, at any depth.
  The storefront would remove the form with its section while Django went on taking answers.

### Field types and their answers

| Field block | Settings that are its rule | An answer (JSON) |
|---|---|---|
| `input` | `type` (`email`, `tel`, `url` are checked, any other is plain text), `minlength`, `maxlength` | A text on one line, at most 500 characters |
| `textarea` | `minlength`, `maxlength` | A text, at most 5,000 characters |
| `checkbox`, `switch`, `toggle` | | `true` or `false` |
| `radio_group` | | The id of the option |
| `select`, `select_menu`, `listbox` | `multiple` | The id of the option, or a list of them |
| `toggle_group` | `type` (`single`, `multiple`) | The same |
| `checkbox_group` | `max` | A list of ids |
| `input_menu` | `mode`, `multiple`, `type` | As `select`. With `mode: autocomplete` the options only suggest, and it is as `input` |
| `input_number`, `slider` | `min`, `max` | A number |
| `input_rating` | `length` (5) | A number from 0 to `length`. 0 is empty |
| `input_date` | `granularity` (`day`; `hour`, `minute` and `second` also ask for a time), `range`, `minValue`, `maxValue` (`YYYY-MM-DD`) | `"2027-03-04"` or `"2027-03-04T10:30"`, with no zone |
| `calendar` | `type` (`date`, `month`, `year`), `range`, `multiple`, `minValue`, `maxValue` | A day. A month or year calendar sends its first day, and only the month or year is kept |
| `input_time` | `range`, `minValue`, `maxValue` (`HH:MM`, two digits each, which the catalogue's schema must enforce) | `"10:30"` or `"10:30:00"` |
| `input_tags` | `max` (50), `maxLength` (200 characters each) | A list of texts |
| `pin_input` | `length` (5), `type` (`number` means digits only) | One text, the boxes joined |
| `color_picker` | `format` (`hex`) | `"#a1b2c3"`, or the CSS function of the format, such as `"rgb(1, 2, 3)"` |

- A number in brackets is what Django takes when the setting is absent. Keep it equal to the
  component's default.
- The 500, 5,000, 50 and 200 limits are ceilings: a higher setting does not raise them.
- A list of chosen days holds at most 50.
- A `range` is `{"start": ..., "end": ...}`, with both given and the end not before the start.
- An empty field may be left out, or sent as `null`, `""` or `[]`.
- `minlength` and `maxlength` count as the browser does, so an emoji is two.

**Not enforced:** `step`, the tags' `duplicate`, and storefront rules such as `fromToday`. They help
while filling in.

**A store cannot write its own pattern.** A regular expression from a page would run on our server
against text from a stranger.

**`file_upload` cannot be released in a form** (`field_not_supported`). Leave it out of the form's
`children.allowed`. The contact form's private storage, scan and purge all hang on a `Contact` row,
so forms cannot take files until that machinery stops requiring one.

## What stops a release

A draft saves whatever the state of its form. A publish, a check of one, a schedule and the publish
of a stored version refuse it (`form_issues`). Each problem points at its setting.

| Code | Problem |
|---|---|
| `form_name_missing`, `form_purpose_missing` | No name, or no purpose |
| `form_without_fields` | No field to fill in |
| `field_label_missing`, `choice_label_missing` | A field or an option has no label |
| `field_choices_missing` | A choice field has no option |
| `field_limits_contradict` | A lowest limit is above the highest |
| `field_limit_invalid` | `minValue` or `maxValue` is no real date or time, such as 31 February, which a schema pattern lets through |
| `field_not_supported` | A `file_upload` field |

A label missing in another language falls back to the default language's, as all content does.

### The purpose is always required

Any text field can collect personal data and Django cannot tell, so every form states its purpose.
The storefront also draws two things before the button (GDPR art. 13):

- **How long answers are kept:** `values.formAnswersRetentionDays` of `GET /api/v1/settings/public`,
  in whole days. `0` means no limit, and the storefront says so.
- **A link to the store's privacy policy**, which names the controller, the legal basis and the
  visitor's rights. Its section on page forms is `PRIVACY_PAGE_FORMS` in
  `src/page_config/legal_texts.py`. Keeping anything new of an answer needs a new revision of it.

The editor tells the store not to ask for health data or other special categories (art. 9), nor for
passwords or card numbers.

## Sending an answer

`POST /api/v1/forms/answers` needs no sign-in. A signed-in customer is recorded.

```json
{
  "answerId": "6f0c3c0e-6a51-4d0a-9d3e-0b8f3f1f9c11",
  "document": "page:quote",
  "version": 7,
  "form": "form_1",
  "locale": "el",
  "path": "/quote",
  "values": {"full_name": "Μαρία Π.", "topic": "topic_b", "news": true},
  "trap": ""
}
```

This answers the following form, in version 7 of `page:quote`:

```json
{
  "type": "form@1",
  "settings": {"name": "Αίτημα προσφοράς", "purpose": "Για να σας απαντήσουμε."},
  "blocks": {
    "full_name": {"type": "input@1", "settings": {"label": "Το όνομά σας", "required": true}},
    "topic": {
      "type": "select@1",
      "settings": {"label": "Τι αφορά;"},
      "blocks": {
        "topic_a": {"type": "select_item@1", "settings": {"label": "Νέα στέγη"}},
        "topic_b": {"type": "select_item@1", "settings": {"label": "Επισκευή"}}
      },
      "blockOrder": ["topic_a", "topic_b"]
    },
    "news": {"type": "checkbox@1", "settings": {"label": "Να με καλέσετε"}}
  },
  "blockOrder": ["full_name", "topic", "news"]
}
```

| Key | What to send |
|---|---|
| `answerId` | A UUID for one set of answers |
| `document`, `version` | `key` and `version` of the document the form is drawn from, as `GET builder/published/<page>` gives them. A form in a footer names `group:footer`. A preview is version 0 and can send nothing |
| `form`, keys of `values` | Block ids: letters, digits, `_` and `-`, at most 64. They are never camel-cased, here or in a refusal. A key of another shape is refused at `values` itself |
| `locale` | The language the page was drawn in |
| `path` | The page's path with no query, which could hold a key. It says which product, when the form is on every product page |
| `trap` | What a field that no visitor sees or reaches by keyboard holds. Always send it |

Keep the `answerId` while the same answers are sent and no `201` has arrived. Changed answers get a
new one. The same id sent twice is one answer: the second also gets `201` and **its content is not
read**, so a correction under the old id is lost.

### Responses

Success is `201 {"answerId": "..."}`. A refused field is named by its id:

```json
{
  "values": {"full_name": ["This field is required."]},
  "code": "required",
  "fields": {"values": {"full_name": [{"message": "This field is required.", "code": "required"}]}}
}
```

Field codes are `required`, `invalid` (another type, or no valid email, phone, address or date),
`min_length`, `max_length`, `min_value`, `max_value`, `invalid_choice`, `too_many` and
`unknown_field`.

| Status, `code` | When | What the page does |
|---|---|---|
| 401 | The sign-in sent with it has expired, and the answer was not read | Sends it again without the sign-in |
| 404 `form_not_found` | No release ever showed this form | Says so |
| 409 `form_changed` | The version was replaced more than `FORM_ANSWER_OLD_VERSION_HOURS` (24) ago | Loads the page again and keeps what was typed |
| 409 `form_closed` | The form is switched off, in that version or in the page as it is now | Says so |
| 413 `answer_too_large` | Over `FORM_ANSWER_MAX_BYTES` (64 KB) as kept, or a request over twice that | Asks for less |
| 429 `throttled` | A budget of the hour or the minute is used up | Waits `Retry-After` |
| 503 `form_answers_full` | The store keeps all it may | Points to the contact page |

### A page that changes while a form is open

- An answer is checked against the version the visitor was shown, for 24 hours after a release
  replaced it. A corrected comma must not cost a visitor what they typed.
- **Switching a form off stops it at once**, for pages opened earlier too. The page as it is now
  holds the form `disabled` or hidden, itself or through what it sits in. This is the store's brake.
- A deleted form or page still takes the answers of old pages for those 24 hours, because it may
  have been made anew.

## Budgets

Nobody's answers use up another's: one visitor cannot fill a form, and spam cannot take a real
answer's place.

| Budget | Counts | Limit |
|---|---|---|
| `form_answer` (throttle scope) | One visitor's tries, over all forms | 10 a minute |
| `FORM_ANSWERS_PER_VISITOR_PER_HOUR` | One visitor's answers that were kept | 40 an hour, a fifth of a form's |
| `FORM_ANSWERS_PER_FORM_PER_HOUR` | One form, from everybody | 200 an hour |
| `FORM_ANSWERS_MAX_KEPT` | The store's answers | 50,000 kept |
| `FORM_ANSWERS_SPAM_PER_FORM_PER_HOUR` | One form's suspected spam | 50 an hour |
| `FORM_ANSWERS_MAX_SPAM_KEPT` | The store's suspected spam | 5,000 kept |

- A visitor is `client_ip_or_peer` ([`client-ip.md`](../client-ip.md)), and an IPv6 one is its /64.
- A refused try counts to the minute and not to the hour, because an office or a school is one
  visitor.

What is full, and who it stops (`tests/integration/forms/test_budgets.py` is this table):

| Full | An answer | One held as spam |
|---|---|---|
| Nothing | 201 | 201 |
| The form's hour | 429 | 201 |
| The form's hour of spam | 201 | 429 |
| Another form's hour | 201 | 201 |
| What the store keeps | 503 | 201 |
| What it keeps of spam | 201 | 503 |
| This visitor's own | 429 | 429 |
| Another visitor's own | 201 | 201 |

### Warning the store before it is full

- The answer that reaches `FORM_ANSWERS_NOTICE_AT_PERCENT` (80%) of `FORM_ANSWERS_MAX_KEPT` mails the
  store's inboxes (`team.form_answers_nearly_full`). The one that fills it mails
  `team.form_answers_full`.
- Each is sent again only after the count has fallen below its mark and passed it again, at most once
  in 7 days. One that comes due sooner goes with the first answer or refusal after that
  (`FormAnswersNotice`, claimed under the lock).
- Spam fills no part of it.

## What is kept

One `forms.FormAnswer` per answer, in the store's schema:

- every question as asked, in the language it was asked in, with its answer. An option is kept as its
  words, and an empty field as `null` (`false` for a box not ticked).
- the form's name and purpose, the page, its version, the path and the time.
- the customer, when signed in.
- the address in the form's first filled `input` of type `email`.

Nothing is read back from the page, so an answer stays readable when the page is edited or deleted.

**No IP address and no browser is kept.** The visitor's budgets count addresses in Redis for at most
an hour (`forms.throttles`).

**Spam is marked, never dropped** (`suspected_spam`): a filled `trap`, or more than three links in one
answer. A browser can fill a hidden field for a real person, and a vanished answer is worse than one
to look through. There is no timed token, because pages are cached for everybody, so it would cost a
request per visitor, and a program can wait.

**Retention.** `forms.tasks.purge_expired_form_answers` runs nightly in every store, suspended ones
too.

- The store setting `FORM_ANSWERS_RETENTION_DAYS` (365; `0` keeps them) applies handled or not.
- Suspected spam that nobody handled goes after `FORM_ANSWERS_SPAM_RETENTION_DAYS` (30) in any store.

**Personal data.** A customer's data export and account erasure cover their answers
([`gdpr-erasure.md`](../gdpr-erasure.md)), including ones sent signed out with one of their verified
addresses. A staging refresh deletes all answers.

## What the store sees

### The email

`team.form_answer` ([`types.md`](../emails/types.md)) has the store's own switch. It holds every
question and answer, the page's path and a link to the answer in the admin. `Reply-To` is the address
in the form's email field, if there is one.

- It goes to the store's inboxes only. A page's settings are public and an AI app may write them, so
  an address there would let a page editor have our server mail a stranger.
- The visitor gets no copy. The address is whatever was typed, so a copy would let anyone send their
  text to any mailbox in the store's name. The page itself says the answer arrived.
- At most `FORM_ANSWER_EMAILS_PER_HOUR` (20) an hour for the whole store. The last one says that the
  next answers wait in the admin.
- Suspected spam is never mailed.

### The admin

**Form answers** (`src/forms/admin.py`) lists answers newest first, filtered by form, page, state
and time.

- The search reads the form's name, the answers, the visitor's email and the path, without case or
  accents. It does not read the questions (`FormAnswer.search_text`).
- Staff read an answer, mark it as handled or not (who and when are kept), and export a CSV with one
  column per question. Only an admin or the owner deletes. Nothing is edited.
- The sidebar and dashboard count answers to look at. The dashboard counts suspected spam apart,
  because it is not mailed and is deleted unread.

## Not a store feature

There is no switch and no plan flag ([`store-features.md`](../store-features.md)). The published form
is the switch. A setting that turned published forms off would leave forms on pages that lose what is
sent.
