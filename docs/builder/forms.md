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
`tests/utils/builder_forms.py` is the same table as data. The storefront may offer
fewer fields and fewer settings than these: only `name`, `purpose`, `label` and
`required` have to be there. One it does offer keeps its name and its type.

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
catalogue's `children.allowed` to refuse. A block that needs a store feature
(`feature`) must not be able to hold a form, at any depth: the storefront would take
the form off the page with its section, and Django would go on taking its answers.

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

**Not enforced:** `step`, the `duplicate` of the tags, and a rule of the storefront's
own such as `fromToday`. They help while filling in; an answer that misses one is
still an answer. **A store cannot write its own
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
`choice_label_missing`, `field_limits_contradict` (the lowest above the highest),
`field_limit_invalid` (a `minValue` or `maxValue` that is no real date or time, such as
31 February, which a pattern lets through) and `field_not_supported`. A label missing in another language falls back to the
default language's, as all content does.

**The purpose is always needed,** not only where a form asks for personal data:
any text can hold some, and Django cannot tell. Beside it, before the button, the
storefront always draws two more things (GDPR art. 13):

- **how long the answers are kept**: `values.formAnswersRetentionDays` of
  `GET /api/v1/settings/public`, a whole number of days; `0` is no limit, and says so;
- the link to the store's privacy policy, which says who the controller is, on which
  basis an answer is kept and what rights the visitor has. Its section on the pages'
  forms is `PRIVACY_PAGE_FORMS` in `src/page_config/legal_texts.py`: a new thing kept of
  an answer is a new revision of it.

The editor's help tells the store not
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

- `answerId`: a UUID for one set of answers. The page keeps it for as long as it sends
  the same answers and has not been told `201`; answers changed since go under a new
  one. The same one twice is one answer: the second is told `201` too, **and what it
  says is not read**, so a correction under the old id would be lost.
- `document`, `version`: `key` and `version` of the document the form is drawn
  from, as `GET builder/published/<page>` gives them (a form in a footer names
  `group:footer`). A preview has version 0 and can send nothing.
- `form` and the keys of `values`: ids of blocks (letters, digits, `_` and `-`, at most
  64; a key of another shape is refused at `values` itself). They travel as written, here and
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
| 401 | the sign-in sent with it has expired; the answer was not read | sends it again without the sign-in |
| 404 `form_not_found` | no release ever showed this form | says so |
| 409 `form_changed` | the version was replaced more than `FORM_ANSWER_OLD_VERSION_HOURS` (24) ago | loads the page again and keeps what was typed |
| 409 `form_closed` | the form is switched off, in the version named or in the page as it is now | says so |
| 413 `answer_too_large` | over `FORM_ANSWER_MAX_BYTES` (64 KB) as it is kept, or a request over twice that | asks for less |
| 429 `throttled` | a budget of the hour or the minute is used up (below) | waits `Retry-After` |
| 503 `form_answers_full` | the store keeps all it may (below) | points to the contact page |

**A page published again while the form was open.** The answer is checked against
the version the visitor was shown, for 24 hours after a release replaced it: a
corrected comma must not cost a visitor what they typed. **A form the store switches
off stops at once**, for pages opened before too: when the page as it is now holds the
form `disabled` or hidden (it, or what it sits in). That is the store's brake. A form
that is deleted, or a page that is, still takes the answers of old pages for those 24
hours, since it may have been made anew.

## Budgets

Nobody's answers use up what is another's: not a visitor's the form's, not spam's a
real answer's.

| Budget | Whose | How many |
|---|---|---|
| `form_answer` | one visitor, over all forms | 10 a minute |
| `FORM_ANSWERS_PER_VISITOR_PER_HOUR` | the same: answers that were kept | 40 an hour, a fifth of a form's |
| `FORM_ANSWERS_PER_FORM_PER_HOUR` | one form, from everybody | 200 |
| `FORM_ANSWERS_MAX_KEPT` | the store | 50,000 kept |
| `FORM_ANSWERS_SPAM_PER_FORM_PER_HOUR` | one form's suspected spam | 50 |
| `FORM_ANSWERS_MAX_SPAM_KEPT` | the store's suspected spam | 5,000 kept |

A visitor is `client_ip_or_peer` ([`client-ip.md`](../client-ip.md)), an IPv6 one by
its /64. A refused try counts to the minute and not to the hour: an office or a school
is one visitor. What is full, and who is stopped by it
(`tests/integration/forms/test_budgets.py` is this table):

| Full | An answer | One held as spam |
|---|---|---|
| nothing | 201 | 201 |
| the form's hour | 429 | 201 |
| the form's hour of spam | 201 | 429 |
| another form's hour | 201 | 201 |
| what the store keeps | 503 | 201 |
| what it keeps of spam | 201 | 503 |
| this visitor's own | 429 | 429 |
| another visitor's own | 201 | 201 |

**The store is told before it is full, and when it is.** The answer that brings it to
`FORM_ANSWERS_NOTICE_AT_PERCENT` (80%) of what it may keep mails its inboxes
(`team.form_answers_nearly_full`), and the one that fills it does again
(`team.form_answers_full`). Each is told once more when the count passes its mark after
having been below it, at most once in 7 days; one that comes due sooner goes with the
first answer or refusal after that (`FormAnswersNotice`, claimed under the lock). Spam
fills no part of it.

## What is kept

One `forms.FormAnswer` per answer, in the store's schema: every question as it was
asked and in the language it was asked in, with its answer (an option by its words,
`null` for one left empty), the form's name and purpose, the page, its version, the
path, the time, the customer when signed in, and the address in the form's first
`input` of type `email`. Nothing is read back from the page, so an answer stays
readable when the page is edited or deleted.

**No IP address and no browser is kept.** The visitor's budget counts addresses in
Redis for an hour at most (`forms.throttles`), and nothing else needs one.

**Spam is marked, never dropped** (`suspected_spam`): a filled `trap`, or more than
three links in one answer. A browser can fill a hidden field for a real person, and
an answer that vanishes is worse than one to look through. There is no timed token:
pages are cached for everybody, so it would cost a request per visitor, and a program
can wait.

**How long.** The store setting `FORM_ANSWERS_RETENTION_DAYS` (365; `0` keeps them),
handled or not. Suspected spam that nobody handled goes after
`FORM_ANSWERS_SPAM_RETENTION_DAYS` (30) in any store.
`forms.tasks.purge_expired_form_answers` runs nightly in every store, suspended ones
too.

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
and time; the search reads the form's name, the answers, the visitor's address and the
path, not the questions, without case or accents (`FormAnswer.search_text`, written
with the answer, under a trigram index). An answer is read, marked as handled (who and when are kept) or as not
handled, exported (a CSV with a column per question) and, by an admin or the owner,
deleted; nothing of it is edited. Those to look at are counted in the sidebar and on
the dashboard; suspected spam nobody looked at has a count of its own there, since it is
not mailed and is deleted unread.

## Not a store feature

There is no switch and no plan flag ([`store-features.md`](../store-features.md)):
the published form is the switch, and a setting that turned published forms off
would leave forms on pages that lose what is sent.
