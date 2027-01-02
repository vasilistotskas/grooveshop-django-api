# The YouTube videos a store's texts embed

A store's texts may embed YouTube videos. The platform looks each one up in the YouTube Data API for two
readers: the storefront, which must know whether a video is Made For Kids before playing it in the page,
and search engines, which are told about a blog post's videos (schema.org `VideoObject`). A store has
nothing to fill in and no setting to switch. Read this before you touch `src/videos/`, a rich text field, or
anything YouTube's policies cover.

| File | What it does |
|---|---|
| `src/videos/texts.py` | which videos the texts embed |
| `src/videos/youtube.py` | the fetch, what is kept and for how long |
| `src/videos/models.py`, `signals.py`, `tasks.py` | the two tables and when they are filled |
| `src/videos/serializers.py` | `embeddedVideos` |
| `src/core/utils/embeds.py` | the one reading of a YouTube embed |
| `src/blog/videos.py` | a post's `videos` |

## What YouTube and Google require

| Source | What it says | Where it is applied |
|---|---|---|
| [Developer policies](https://developers.google.com/youtube/terms/developer-policies) III.A.1 | "API Clients must display a link to YouTube's Terms of Service", and must state in their own terms that users agree to be bound by them | the seeded terms of use (`page_config.legal_texts.TERMS_YOUTUBE_VIDEOS`); the link at each video is the storefront's |
| III.A.2 | the privacy policy must notify users that the client uses YouTube API Services, and link the Google Privacy Policy | the YouTube row of the generated list of recipients (`page_config.legal_disclosures`) |
| III.E.4.d | Non-Authorized Data is stored "not longer than 30 calendar days", then deleted or refreshed | the daily refresh and purge; no database dump holds the rows |
| III.E.4.j | "look up the Made For Kids status of each YouTube video that it embeds", and turn off tracking for those | `EmbeddedVideo.made_for_kids`, served as `embeddedVideos`; the storefront plays no such video in the page |

- [`videos.list`](https://developers.google.com/youtube/v3/docs/videos/list) takes up to 50 ids, works with an
  API key for public videos, and leaves out an id that is unknown, private or removed.
  [`status.madeForKids`](https://developers.google.com/youtube/v3/docs/videos#status.madeForKids) is in its
  `status` part.
- [Quota](https://developers.google.com/youtube/v3/determine_quota_cost): one unit per request, whatever the
  number of ids; 10,000 a day by default, reset at midnight Pacific Time.
- The key goes in the `x-goog-api-key` header, which
  [Google recommends](https://docs.cloud.google.com/docs/authentication/api-keys-use) over an address.
- [Google Search, `VideoObject`](https://developers.google.com/search/docs/appearance/structured-data/video):
  `name`, `thumbnailUrl` and `uploadDate` are required. `contentUrl` is the video file, which YouTube does
  not give, so `embedUrl` stands for it. Google shows a video result only for a page whose main purpose is
  the video, so for an ordinary post this only describes the page.

## Which texts count

`videos.texts` is the one place that finds a store's videos:

- **every `RichTextField` column**, found by its class, so a new column is covered at once
  (`tests/unit/videos/test_texts.py` lists them). A newsletter campaign's body is left out: no page shows it,
  and its validator refuses every player ([newsletter](newsletter.md));
- **the page builder**: every text in the drafts, the current release and the scheduled publishes.

All languages, drafts and scheduled content included, so a video is known when its text goes live.

## `embeddedVideos`: Made For Kids or not

Every answer that carries one of those texts lists its videos, in every language, each once:

```json
"embeddedVideos": [
  {"videoId": "eIiZ-JHL5aw", "madeForKids": false},
  {"videoId": "dQw4w9WgXcQ", "madeForKids": null}
]
```

- **`null` means not known, never no.** The video was never looked up, YouTube does not answer about it,
  there is no key, or the last answer is older than `YOUTUBE_DETAILS_MAX_AGE_DAYS`. The storefront treats it
  as Made For Kids.
- **Which answers carry it.** Every serializer whose `translations` carry a rich text mixes in
  `EmbeddedVideosMixin`; `test_every_answer_that_carries_a_rich_text_lists_its_videos` fails for one that does
  not. That includes products wherever nested, categories, posts and feeds, authors, content pages, pay ways,
  what an AI app reads or writes of these (`src/agent/actions/`), and the page builder's published page, index
  and previews.
- **Search results do not carry it**: they show an excerpt, never a player.
- An answer costs one query whatever its rows, and none when no text embeds a video.
- The page builder caches a release's answer, which never changes. What is known of a video does, so it is
  added to the finished answer, never cached with it.

## `videos`: what a post tells a search engine

`GET /api/v1/blog/post/<id>` always carries `videos`, empty when nothing is known. Lists of posts do not.

| Field | Value |
|---|---|
| `videoId` | YouTube's 11 characters |
| `name`, `description` | YouTube's title and description; the description may be empty |
| `thumbnailUrl` | the largest thumbnail the API lists, on `i.ytimg.com` |
| `uploadDate` | `snippet.publishedAt`, ISO 8601 with an offset |
| `duration` | ISO 8601 as YouTube gives it (`PT4M13S`) |
| `embedUrl` | `https://www.youtube-nocookie.com/embed/<id>` |

- The videos are those of the body the reader gets (the language of `X-Language`), in its order, each once.
  A post with no text in that language shows the store's language, else any it has, like the storefront's
  `extractTranslated`.
- An embed counts as a video by `youtube_video_id`, the same reading as the storefront's `parseYouTubeEmbed`
  (`shared/utils/embeds.ts`): `/embed/<id>` on either YouTube origin, never a playlist. **Change them
  together.**
- The thumbnail is taken from YouTube's answer, not built from the id, because the sizes that exist differ per
  video. It is public and unsigned. The poster the page draws is another picture, from our media service.

## Where it is kept

| Table | A row says | Kept |
|---|---|---|
| `EmbeddedVideo` | a text of the store embeds this video; `made_for_kids` and `checked_at` are YouTube's answer | while a text embeds it; the answer 28 days unrefreshed |
| `YouTubeVideo` | the details a page may describe it by (database table `blog_youtubevideo`) | 28 days unrefreshed |

- There are two because the first is the store's own fact: its privacy policy names YouTube while it has a
  row. A video can also have a status and no details (a live broadcast has no length yet).
- Both are **per store**, although the data is the same for every store. A shared table would need to know
  which stores still embed a video, purge every store on a change, and tell one store what another embeds. The
  price of per-store tables is one quota unit a day per store and 50 videos.

## When they are fetched

| Moment | What happens |
|---|---|
| A text, builder draft or new release is saved | `videos.signals` queues `fetch_new_youtube_videos` after the commit; it records the ids and asks for those unknown |
| Every day 03:00 (`refresh-youtube-videos`, active stores) | drops videos no text embeds (only those last seen before the run), then asks again for every other one, 50 a request |
| Every day 04:00 (`purge-expired-youtube-videos`, every store) | deletes the details and empties the statuses older than `YOUTUBE_DETAILS_MAX_AGE_DAYS` (28), two days inside YouTube's 30. Answers leave such rows out even if the purge does not run |

The daily refresh also fills a store whose texts already existed. To do it at once:

```bash
uv run python manage.py refresh_youtube_videos --all-tenants --dry-run  # counts; asks and writes nothing
uv run python manage.py refresh_youtube_videos --all-tenants
```

Both report, per store, how many videos its texts embed and how many are, are not or are not known to be Made
For Kids. A store that fails does not stop the others, and the run fails at its end.

### When a video has no details

The details are dropped, or never stored, when YouTube leaves the video out of its answer, when its owner does
not let other sites play it (`status.embeddable`), while it is an unfinished broadcast or premiere (no
duration), and when it has no thumbnail.

- **Each item is judged by itself before anything is written** (`_usable` runs the model's validators: an
  `https` thumbnail, a non-zero ISO 8601 duration, a date with offset, a title, no character PostgreSQL cannot
  hold). A value the storefront would refuse would take the whole post page down.
- An item that fails gives no details: one `WARNING` names its id and what is wrong, never YouTube's text.
- The status is judged separately: anything but a boolean is not known.
- One transaction stores one request's answer, with rows locked, so the purge cannot delete one being kept.

### What a change purges

A run that finds nothing new only moves dates, and purges nothing.

- **Details**: `videos.YouTubeVideo` is in the `blog` surface's `invalidated_by`. A row that had expired and is
  fetched again unchanged counts as a change, because it was hidden.
- **A status**: what a save of each text that embeds the video would purge.
- **The store's first video, or one that goes**: the content pages, for the privacy policy.

## The key

`YOUTUBE_DATA_API_KEY` is one key for the platform, from the environment. Restrict it to the YouTube Data API
v3. It is sent in a header only, never logged, and not sent on to a redirect.

| Problem | What happens |
|---|---|
| No key | no request; what is kept stays until it expires |
| Key refused (401, 403, or 400 `API_KEY_INVALID`, `keyInvalid`, `keyExpired`) | no retry |
| Quota spent (`quotaExceeded`, `dailyLimitExceeded`, or a 429 that does not say it is the rate) | no retry; the next daily run asks again |
| Too fast (403 `rateLimitExceeded`, 429), 5xx, no connection | retried three times from 60 s; the next daily run covers one that gave up |
| Any other 4xx | raised at once: the request is wrong |

The person saving a text sees none of these. The first three are the same for every store, so the daily run
reports each once a day for the platform (`report_once`), and a save logs them at `INFO`. A refused key is an
`ERROR`, which alerts, because after 28 days nothing would be known about any video of any store. A missing key
and a spent quota are a `WARNING`.

## The legal texts

- **Privacy policy:** a "Google (YouTube)" row appears in the generated list of recipients while the store has
  an `EmbeddedVideo`. A store that wrote its own policy gets it only if it kept that list
  (`<div id="data-recipients">`); otherwise it names YouTube itself.
- **Terms of use:** the seeded terms carry a paragraph with the link to YouTube's Terms of Service. A store
  that edited its terms gets the notice the admin shows for such updates. The paragraph speaks of using the
  videos, not the site, because no player loads before a visitor plays one.

## Personal data, staging and backups

The rows hold a video's public details, no customer data: erasure and data export do not touch them, and the
staging anonymiser keeps them (`NOT_PERSONAL`).

**No database dump may hold the rows**, because a backup copy lives longer than YouTube's 30 days.

- The backups leave them out (`DATABASE_DUMP_EXCLUDED_DATA` in `src/settings/schedule.py`, which
  `backup_database` reads).
- The staging refresh takes its own dump outside Django
  (`grooveshop-infrastructure/scripts/staging-refresh.sh`), which passes
  `--exclude-table-data='*.videos_embeddedvideo'` and `--exclude-table-data='*.blog_youtubevideo'`.
- **Any other dump needs the same two flags.**
- A restored database has the two tables empty: each video opens on YouTube and no privacy policy names it,
  until the daily run or `refresh_youtube_videos --all-tenants`.

## Tests

| Tests | What they cover |
|---|---|
| `tests/unit/core/utils/test_embeds.py` | which videos a text embeds |
| `tests/unit/videos/` | texts, fetch, statuses, refresh, purge, failures, command |
| `tests/integration/videos/test_answers.py` | `embeddedVideos` and its queries |
| `tests/integration/blog/post/test_post_videos.py` | a post's `videos` |
| `tests/unit/page_config/test_migration_terms_youtube_videos.py` | the terms |
| `tests_mt/test_videos_isolation.py` | two real store schemas |

No test calls YouTube: `tests/utils/youtube.py` holds answers in its shape.
