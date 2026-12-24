# The YouTube videos a store's texts embed

A store's texts may embed YouTube videos. The platform looks each one up in the YouTube
Data API, for two readers: the storefront, which must know whether a video is Made For
Kids before it plays it in the page, and a search engine, which is told about the videos
of a blog post (schema.org `VideoObject`). It works for every store, with nothing to fill
in and no setting. Source: the `videos` app (`src/videos/`): `texts.py` (which videos the
texts embed), `youtube.py` (the fetch, what is kept and for how long), `models.py`,
`signals.py`, `tasks.py`, `serializers.py` (`embeddedVideos`); `src/core/utils/embeds.py`
(the one reading of a YouTube embed); `src/blog/videos.py` (a post's `videos`). The code
wins over this page.

## What the official pages say

- [`videos.list`](https://developers.google.com/youtube/v3/docs/videos/list): up to
  50 ids a request; an API key is enough for public videos; an id that is unknown
  or not accessible (private, removed) is left out of `items`.
- [Quota](https://developers.google.com/youtube/v3/determine_quota_cost): one unit a
  request, whatever the number of ids; 10,000 units a day by default, back at
  midnight Pacific Time.
- [API keys](https://docs.cloud.google.com/docs/authentication/api-keys-use): in the
  `x-goog-api-key` header, which Google recommends over the `key` parameter because
  an address exposes it.
- [Developer policies](https://developers.google.com/youtube/terms/developer-policies)
  (last updated 6 November 2026, read on 23 December 2026):

  | Clause | What it says | Where it is applied |
  |---|---|---|
  | III.A.1 | "API Clients must display a link to YouTube's Terms of Service (https://www.youtube.com/t/terms), and they must also state in their own terms of use that, by using those API Clients, users are agreeing to be bound by the YouTube Terms of Service." | The seeded terms of use (`page_config.legal_texts.TERMS_YOUTUBE_VIDEOS`); the link at each video is the storefront's |
  | III.A.2 | The privacy policy must "notify users that the API Client uses YouTube API Services" and "reference and link to the Google Privacy Policy" | The YouTube row of the generated list of recipients (`page_config.legal_disclosures`) |
  | III.E.4.d | "API Clients may temporarily store limited amounts of Non-Authorized Data for as long as is necessary for the purposes of the API Client but not longer than 30 calendar days", then "must either delete or refresh the stored data" | The daily refresh and purge; the rows are in no database dump |
  | III.E.4.j | "API Clients must look up the Made For Kids status of each YouTube video that it embeds on its site or app [...]. For each video that is designated Made For Kids, API Clients must turn off tracking and make sure that all data collection with respect to that player is compliant with applicable law(s)" | `EmbeddedVideo.made_for_kids`, served as `embeddedVideos`; the storefront plays no such video in the page |

- [`status.madeForKids`](https://developers.google.com/youtube/v3/docs/videos#status.madeForKids)
  is a boolean of the `status` part, which the request asks for.
- [Google Search, `VideoObject`](https://developers.google.com/search/docs/appearance/structured-data/video):
  `name`, `thumbnailUrl` and `uploadDate` are required; `contentUrl` is the video
  file itself, which YouTube does not give, so `embedUrl` stands for it. Google shows
  a video result only for a page whose main purpose is the video, so for an ordinary
  post this describes the page and promises no video result.

## The texts

`videos.texts` is the one place that finds the videos of a store:

- every `RichTextField` column, found by its class: the body of a post and of a content
  page, an author's bio, a product's description and safety information, a product
  category's description and
  footer text, a blog category's intro and footer text, a pay way's description,
  instructions and confirmation note. A new column is covered from the day it exists;
  `tests/unit/videos/test_texts.py` lists them. The one left out is a newsletter campaign's
  body: no page shows it, and its validator refuses every player (`docs/newsletter.md`).
- the page builder: every text inside the drafts, the current release and the publishes
  that wait for their time.

In every language, drafts and scheduled content included, so what is known about a video
is there when its text goes live.

## `embeddedVideos`: Made For Kids or not

Every answer that carries one of those texts lists the videos in it, in every language,
each once:

```json
"embeddedVideos": [
  {"videoId": "eIiZ-JHL5aw", "madeForKids": false},
  {"videoId": "dQw4w9WgXcQ", "madeForKids": null}
]
```

- **`null` is not known, never no.** The video was never looked up, YouTube does not
  answer about it (private, removed), there is no key, or the last answer is older than
  `YOUTUBE_DETAILS_MAX_AGE_DAYS`. The storefront treats it as a video that is Made For Kids.
- **Which answers.** Every serializer whose `translations` carry a rich text
  (`EmbeddedVideosMixin`; `test_every_answer_that_carries_a_rich_text_lists_its_videos`
  fails for one that does not): products, in every shape and wherever one is nested (the
  list covers the safety information too, which only the product's page carries),
  product categories, a post's detail and feed, authors, a blog category's detail, a
  content page's detail, pay ways, and what an AI app reads or writes of a category, a
  product or a post (`src/agent/actions/`). And the page builder's published page, index and
  previews. Search results do not: they carry a text to show an excerpt of, never to draw.
- **One query for an answer**, whatever its rows, and none when no text in it embeds a
  video: the store's statuses are read once and kept in the serializer context.
- **The page builder's answers are cached for a release**, which never changes. What is
  known of a video does, so it is added to the finished answer and never cached with it.

## `videos`: what a post tells a search engine

`GET /api/v1/blog/post/<id>` carries `videos`, always present and empty when nothing
is known. Lists of posts do not carry it.

| Field | What it is |
|---|---|
| `videoId` | The 11 characters of YouTube's id |
| `name`, `description` | YouTube's title and description; the description may be empty |
| `thumbnailUrl` | The largest thumbnail the API lists for the video, on `i.ytimg.com` |
| `uploadDate` | `snippet.publishedAt`, ISO 8601 with an offset |
| `duration` | ISO 8601 as YouTube gives it (`PT4M13S`) |
| `embedUrl` | `https://www.youtube-nocookie.com/embed/<id>`, the player the page loads |

- **Which videos.** The ones of the body the reader gets, in its order, each once.
  The body is the one in the language asked for (`X-Language`). A post with no text at
  all in it shows in the store's language, else in any it has, the storefront's own
  rule (`extractTranslated`).
- **What counts as a video** is `youtube_video_id`, the same reading as the
  storefront's `parseYouTubeEmbed` (`shared/utils/embeds.ts`): `/embed/<id>` on
  either YouTube embed origin, never a playlist. Change them together.
- **The thumbnail** is YouTube's own address, taken from the answer and not built from
  the id, because which sizes exist differs per video. It is public, it is not signed,
  and `i.ytimg.com/robots.txt` lets a crawler fetch it. The poster the page itself
  draws is another picture: 480x360, from our media service.

## Where it is kept

| Table | A row says | Lives |
|---|---|---|
| `EmbeddedVideo` | a text of the store embeds this video; `made_for_kids` and `checked_at` are YouTube's answer | as long as a text embeds it; the answer, 28 days unrefreshed |
| `YouTubeVideo` | the details a page may describe it by | 28 days unrefreshed |

Two tables, because the first says something of the store's own: its privacy policy names
YouTube while it has a row. And because a video can have a status and no details: a live
broadcast has no length yet, and plays all the same.

Both are tables of each store, though what they hold of a video is the same for every
store. One table for the platform would save a request a day for a video
two stores share, and would cost: knowing which stores still embed a video before its
row can go, a purge in every store when one changes, and a row that says to one store
what another embeds. In the store's schema it is dropped with the store, a write purges
that store alone, and "does a text still embed it" is a question about this store's
texts. The price is one quota unit a day per store and 50 videos.

## When they are fetched

| Moment | What happens |
|---|---|
| A text is saved | `videos.signals` queues `fetch_new_youtube_videos` after the commit with the ids in it; the task records them and asks for those the store does not know. The same for a page builder draft and for a new release (a rollback saves nothing else). |
| Every day, 03:00 | `refresh-youtube-videos` (every active store): drops the videos no text embeds any more (only those last seen before the run, so a text saved meanwhile keeps its own), then asks again for every other one, known or not, 50 to a request. |
| Every day, 04:00 | `purge-expired-youtube-videos` (every store, suspended ones too): deletes the details, and empties the statuses, last fetched more than `YOUTUBE_DETAILS_MAX_AGE_DAYS` (28) ago, two days inside YouTube's 30. The answers leave such a row out too, so none is used even while the purge does not run. |

The daily refresh is also what fills a store whose texts were there before. To do it at
once, after a release or on a restored database:

```bash
manage.py refresh_youtube_videos --all-tenants --dry-run  # counts; asks and writes nothing
manage.py refresh_youtube_videos --all-tenants
```

Both say, for each store, how many videos its texts embed, in which texts, and how many
are Made For Kids, are not, or are not known. A store that fails leaves the others and
fails the run at its end.

A video has no details, and those kept of it go, when YouTube leaves it out of the answer
(private, removed), when its owner does not let other sites play it
(`status.embeddable`), while it is a live broadcast or a premiere that has not ended (no
duration yet), and when it has no thumbnail.

**Each video is judged by itself, before anything is written.** `_usable` runs the
model's validators on every item: the thumbnail an `https` address a browser can read,
the duration ISO 8601 and not zero, the date with its offset, the title not empty, no
character PostgreSQL cannot hold. They are what the storefront's schema asks, and a value
it refused would take the whole post's page down. An item that fails, or lacks a field,
gives no details: one `WARNING` names its id and what is wrong with it, never YouTube's own
text, and the other videos and requests go on. The status is judged apart (`_statuses`):
anything but a boolean is not known.

**One transaction for a request's answer** (`_keep`): the rows are read under a lock and
written before it is released, so the purge cannot delete one that is being kept.

**The pages' caches.** Only a change of what is shown purges anything; a run that finds
nothing new moves dates with an `update`.

- The details: `videos.YouTubeVideo` is in the `blog` surface's `invalidated_by`. A row
  that had run out of time and is fetched again unchanged counts as a change: it was
  hidden, and shows again.
- A status: what a save of each text that embeds the video would purge
  (`_purge_answers_with`), so a video of one product does not empty the blog's cache.
- The store's first video, and one that goes: the content pages, for the privacy policy.

## The key

`YOUTUBE_DATA_API_KEY`, one for the platform, in the environment. Restrict it to the
YouTube Data API v3. It is sent in a header only, is never logged, and is not sent on to
a redirect.

| Problem | What happens |
|---|---|
| No key | No request. What is kept stays until it runs out of time. |
| Refused (401, 403, or 400 `API_KEY_INVALID`, `keyInvalid`, `keyExpired`) | No retry. |
| Quota spent (`quotaExceeded`, `dailyLimitExceeded`, or a 429 that does not say it is the rate) | No retry; the next daily run asks again. |
| Too fast (403 `rateLimitExceeded`, 429), 5xx, no connection | Retried three times, from 60 s (`core.retry`). The next daily run covers a fetch that gave up. |
| Any other 4xx | Raised at once: the request is wrong. |

None of them reaches the person saving the text. The first three are the same for every
store, so the daily run says each once a day for the whole platform (`report_once`, a flag
in the public schema's cache), with Google's reason, and a save says them at `INFO`. A
refused key is an `ERROR`, which alerts: it does not pass by itself, and after 28 days
nothing would be known about any video of any store. A missing key and a spent quota are a
`WARNING`.

## The legal texts

- **Privacy policy:** a row "Google (YouTube)" in the generated list of recipients while
  the store has an `EmbeddedVideo`. A policy the store wrote itself has the row only if it
  kept that list (`<div id="data-recipients">`); otherwise the store names YouTube in it.
  The row says what Google receives once a visitor plays a video and that the store uses
  YouTube API Services, and links Google's Privacy Policy.
- **Terms of use:** revision 12 (`page_config` 0046) adds one paragraph with the link to
  YouTube's Terms of Service to a text the store has not edited; an edited one gets the
  notice the admin shows for such updates. It speaks of using the videos, not the site: the
  terms say that browsing binds a visitor to no term, and no player loads before the
  visitor plays a video.

## Personal data, staging, backups

The rows hold a video's public details and no customer's data, so a customer's erasure
and data export do not touch them, and the staging anonymiser keeps them
(`NOT_PERSONAL`). A staging database starts with none (below) and is filled by its own
daily run, if it has a key.

**No dump may hold their rows.** The backups leave them out
(`DATABASE_DUMP_EXCLUDED_DATA`, `src/settings/schedule.py`, which `backup_database`
reads): an off-site copy lives for about five weeks, longer than YouTube's 30 days, and it
is the only backup of the database. The staging refresh takes a dump of its own, outside
Django (`grooveshop-infrastructure/scripts/staging-refresh.sh`), so it names the two
tables itself:

```bash
--exclude-table-data='*.videos_embeddedvideo' --exclude-table-data='*.blog_youtubevideo'
```

A new dump made any other way needs the same two flags. A restored
database has the two tables, empty: nothing is known about any video, so each opens on
YouTube and no privacy policy names it, until the next daily run or
`manage.py refresh_youtube_videos --all-tenants`. Dumps made before this rule keep the
details until they are pruned.

## Tests

`tests/unit/core/utils/test_embeds.py` (which videos a text embeds), `tests/unit/videos/`
(the texts, the fetch, the statuses, the refresh, the purge, every failure, the command),
`tests/integration/videos/test_answers.py` (`embeddedVideos` and its queries),
`tests/integration/blog/post/test_post_videos.py` (a post's `videos`),
`tests/unit/page_config/test_migration_terms_youtube_videos.py` (the terms),
`tests_mt/test_videos_isolation.py` (two real store schemas). No test calls YouTube:
`tests/utils/youtube.py` holds answers in its shape.
