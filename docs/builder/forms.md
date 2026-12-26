# Page builder: the forms a store makes

A form is an element of a page. Its fields, their rules and their texts are
settings in the page's document and nowhere else. The storefront draws it; Django
checks what a visitor sends against the form **as it was published**, and keeps
it. Source: `src/builder/forms.py` (what Django reads of a form, and what stops
its release), `src/builder/published.py` (`released_document`), `src/forms/`
(`answering.py`, the only writer of an answer; `values.py`, one check per field;
`emails.py`, `tasks.py`, `admin.py`, `views.py`, `errors.py`, `models.py`). The code
wins over this page.

**This page is the contract with the storefront.** Until its catalogue has a
block called `form`, no form can be placed and nothing below happens.

## The blocks and settings Django reads

Everything else about a field (its look, its icon, `placeholder`, `step`,
`description`) is the storefront's alone: Django neither reads nor checks it.
`tests/unit/builder/test_forms_contract.py` holds the pinned catalogues to this
table from the moment they have a `form`; `CONTRACT` in
`tests/utils/builder_forms.py` is the same table as data.

| Block | Setting | Meaning |
|---|---|---|
| `form` | `name` | what the store's team calls the form. Needed to publish |
| | `purpose` | what the visitor is told the answers are for, `translatable`. Needed to publish |
| | `disabled` | the form shows and takes no answer |
| every field | `label` | the question, `translatable`. Needed to publish: an answer is read by it |
| | `required` | it cannot be left empty; a `checkbox`, `switch` or `toggle` must be ticked |
| | `disabled`, and `readonly` where the component has it | the visitor cannot fill it in, so it is not asked and takes no answer |
| an option (each child block of a choice, whatever its type) | `label` | the words, `translatable`. Needed to publish |
| | `disabled` | it cannot be chosen |

A block's own `disabled` (hidden in the editor, beside `settings`) hides it and
all it holds, as everywhere. A field may sit at any depth below its form (in
columns, in a card); a field outside a form, or a form inside a form, is for the
catalogue's `children.allowed` to refuse.

| Field block | Settings that are its rule | An answer (JSON) |
|---|---|---|
| `input` | `type` (`email`, `tel`, `url` are checked, any other is plain text), `minlength`, `maxlength` | a text, at most 500 characters, on one line |
| `textarea` | `minlength`, `maxlength` | a text, at most 5,000 |
| `checkbox`, `switch`, `toggle` | | `true` or `false` |
| `radio_group` | | the id of the option |
| `select`, `select_menu`, `listbox` | `multiple` | the id of the option, or a list of them |
| `toggle_group` | `type` (`single`, `multiple`) | the same |
| `checkbox_group` | `max` | a list of ids |
| `input_menu` | `mode` (`autocomplete`: the options only suggest), `multiple`, `type` | as `select`; with `autocomplete` as `input` |
| `input_number`, `slider` | `min`, `max` | a number |
| `input_rating` | `length` (5) | a number from 0 to it; 0 is empty |
| `input_date` | `granularity` (`day`; `hour`, `minute`, `second` ask for a time too), `range`, `minValue`, `maxValue` (`YYYY-MM-DD`) | `"2027-03-04"` or `"2027-03-04T10:30"`, no zone |
| `calendar` | `type` (`date`, `month`, `year`), `range`, `multiple`, `minValue`, `maxValue` | a day; for a month or a year its first day |
| `input_time` | `range`, `minValue`, `maxValue` (`HH:MM`, two digits each: the schema has to hold them to it) | `"10:30"` or `"10:30:00"` |
| `input_tags` | `max` (50), `maxLength` (200 characters each) | a list of texts |
| `pin_input` | `length` (5), `type` (`number`: digits only) | one text, the boxes joined |
| `color_picker` | `format` (`hex`) | `"#a1b2c3"`, or the CSS function of the format, such as `"rgb(1, 2, 3)"` |

A `range` is `{"start": ..., "end": ...}`, both given. A number in brackets is what
Django takes when the setting is absent; keep it equal to the component's default.
A field left empty may be left out, or be `null`, `""` or `[]`. `minlength` and
`maxlength` count as the browser does (an emoji is two).

**Not enforced:** `step`, and the `duplicate` of the tags. They help while filling
in; an answer off the step is still an answer. **A store cannot write its own
pattern**: a regular expression from a page would run on our server against a
text from a stranger.

**`file_upload` cannot be released in a form** (`field_not_supported`). The contact
form's private storage, scan and purge hang on a `Contact` row: an upload is
claimed by one, swept without one and downloaded through its admin. Taking files
here needs that machinery to stop asking for a `Contact` first. Leave the field out
of the form's `children.allowed` until then.

## What stops a release

A draft saves whatever the state of its form. A publish, a check of one, a
schedule and the publish of a stored version refuse it (`form_issues`), each
problem at the setting's own pointer: `form_name_missing`, `form_purpose_missing`,
`form_without_fields`, `field_label_missing`, `field_choices_missing`,
`choice_label_missing`, `field_limits_contradict` (the lowest above the highest)
and `field_not_supported`. A label missing in another language falls back to the
default language's, as all content does.

**The purpose is always needed,** not only where a form asks for personal data:
any text can hold some, and Django cannot tell. Beside it the storefront always
draws the link to the store's privacy policy, which says who the controller is and
what rights the visitor has (GDPR art. 13). The editor's help tells the store not
to ask for health data or other special categories (art. 9), nor for passwords or
card numbers.

## Sending an answer

`POST /api/v1/forms/answers`, no sign-in; a customer who is signed in is recorded.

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

for this form of version 7 of `page:quote`:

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

- `answerId`: a UUID the page makes when the form is opened and keeps until it is
  told `201`; then a new one. The same one twice is one answer, answered the same.
- `document`, `version`: `key` and `version` of the document the form is drawn
  from, as `GET builder/published/<page>` gives them (a form in a footer names
  `group:footer`). A preview has version 0 and can send nothing.
- `form` and the keys of `values`: ids of blocks. They travel as written, here and
  in a refusal, never camel-cased.
- `path`: the page's path alone, so that the answer to a form on every product's
  page says which product. No query: it can hold a key.
- `trap`: a field no visitor sees or reaches with the keyboard. Send what it holds.

`201 {"answerId": "..."}`. A refusal of a field names it by its id:

```json
{
  "values": {"full_name": ["This field is required."]},
  "code": "required",
  "fields": {"values": {"full_name": [{"message": "This field is required.", "code": "required"}]}}
}
```

Codes of a field: `required`, `invalid` (another type, or not an email address, a
phone number, an address, a date), `min_length`, `max_length`, `min_value`,
`max_value`, `invalid_choice`, `too_many`, `unknown_field`.

| Status, `code` | When | What the page does |
|---|---|---|
| 404 `form_not_found` | no release ever showed this form | says so |
| 409 `form_changed` | the version was replaced more than `FORM_ANSWER_OLD_VERSION_HOURS` (24) ago | loads the page again and keeps what was typed |
| 409 `form_closed` | the form is `disabled` | says so |
| 413 `answer_too_large` | over `FORM_ANSWER_MAX_BYTES` (64 KB) as it is kept | asks for less |
| 429 `throttled` | one visitor sent more than 10 in a minute, or all together 200 to this form in an hour | waits `Retry-After` |
| 503 `form_answers_full` | the store keeps `FORM_ANSWERS_MAX_KEPT` (50,000) | points to the contact page |

**A page published again while the form was open.** The answer is checked against
the version the visitor was shown, for 24 hours after a release replaced it. A
corrected comma must not cost a visitor what they typed, and a form the store took
down must stop.

## What is kept

One `forms.FormAnswer` per answer, in the store's schema: every question as it was
asked and in the language it was asked in, with its answer (an option by its words,
`null` for one left empty), the form's name and purpose, the page, its version, the
path, the time, the customer when signed in, and the address in the form's first
`input` of type `email`. Nothing is read back from the page, so an answer stays
readable when the page is edited or deleted.

**No IP address and no browser is kept.** The visitor's budget counts addresses in
Redis for a minute (`forms.throttles`), and nothing else needs one.

**Spam is marked, never dropped** (`suspected_spam`): a filled `trap`, or more than
three links in one answer. A browser can fill a hidden field for a real person, and
an answer that vanishes is worse than one to look through. There is no timed token:
pages are cached for everybody, so it would cost a request per visitor, and a program
can wait.

**How long.** The store setting `FORM_ANSWERS_RETENTION_DAYS` (365; `0` keeps them),
handled or not. `forms.tasks.purge_expired_form_answers` runs nightly in every store,
suspended ones too.

The answers of a customer are in their data export and go with their account
([`gdpr-erasure.md`](../gdpr-erasure.md)). A staging refresh deletes all of them.

## What the store sees

**The email** `team.form_answer` ([`types.md`](../emails/types.md)), with the store's
own switch: every question and its answer, the page's path and a link to the answer
in the admin. `Reply-To` is the address in the form's email field, when it has one.

- It goes to the store's inboxes and nowhere else. A page's settings are public and an
  AI app may write them: an address there would be published, and would let anyone who
  edits a page have our server mail a stranger.
- The visitor gets no copy. The address is whatever was typed, so a copy would let
  anyone send a text of theirs to any mailbox in the store's name. The page itself says
  that the answer arrived.
- At most `FORM_ANSWER_EMAILS_PER_HOUR` (20) an hour for the whole store, and the last
  one says that the next answers wait in the admin. Suspected spam is never mailed.

**The admin** (`src/forms/admin.py`): "Form answers", newest first, by form, page, state
and time; the search reads the answers, the visitor's address and the path, not the
questions. An answer is read, marked as handled (who and when are kept) or as not
handled, exported (a CSV with a column per question) and, by an admin or the owner,
deleted; nothing of it is edited. Those to look at are counted in the sidebar and on
the dashboard.

## Not a store feature

There is no switch and no plan flag ([`store-features.md`](../store-features.md)):
the published form is the switch, and a setting that turned published forms off
would leave forms on pages that lose what is sent.
