# The videos of a blog post

A blog post that embeds YouTube videos lists what YouTube says about them on its
detail answer (`videos`), so the storefront can describe them to a search engine
(schema.org `VideoObject`). It works for every store, with nothing to fill in and
no setting. Source: `src/blog/youtube.py` (the fetch and the read),
`src/blog/models/video.py` (`YouTubeVideo`), `src/core/utils/embeds.py` (which
videos a text embeds), `src/blog/tasks.py`, `src/blog/signals.py`,
`src/blog/serializers/video.py`. The code wins over this page.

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
- [Developer policies, III.E.4](https://developers.google.com/youtube/terms/developer-policies):
  data that needed no user's authorisation is stored for 30 days at most, then it is
  refreshed or deleted, and what is shown is to be the most current.
- [Google Search, `VideoObject`](https://developers.google.com/search/docs/appearance/structured-data/video):
  `name`, `thumbnailUrl` and `uploadDate` are required; `contentUrl` is the video
  file itself, which YouTube does not give, so `embedUrl` stands for it. Google shows
  a video result only for a page whose main purpose is the video, so for an ordinary
  post this describes the page and promises no video result.

## The answer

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

## Where the details live

`YouTubeVideo` is a table of each store, one row per video, though the details are the
same for every store. One table for the platform would save a request a day for a video
two stores share, and would cost: knowing which stores still embed a video before its
row can go, a purge in every store when one changes, and a row that says to one store
what another embeds. In the store's schema it is dropped with the store, a write purges
that store alone, and "does a post still embed it" is a question about this store's
posts. The price is one quota unit a day per store and 50 videos.

## When they are fetched

| Moment | What happens |
|---|---|
| A post's text is saved | `blog.signals.fetch_videos_of_saved_post` queues `fetch_new_youtube_videos` after the commit with the ids of the body; the task asks for those the store does not know. Drafts and scheduled posts too, so the details are there when they go live. |
| Every day, 03:00 | `refresh-youtube-videos` (every active store): drops the rows of videos no post embeds any more (only rows older than the run, so a post saved meanwhile keeps its own), then asks again for every video that is embedded, known or not, 50 to a request. |
| Every day, 04:00 | `purge-expired-youtube-videos` (every store, suspended ones too): deletes what was last fetched more than `YOUTUBE_DETAILS_MAX_AGE_DAYS` (28) ago, two days inside YouTube's 30. The answer leaves such a row out too, so none is shown even while the purge does not run. |

The daily refresh is also what fills a store whose posts were there before: there is no
separate command. To fill a store at once, run the schedule entry by hand from the
platform admin.

A video gives nothing, and its row goes, when YouTube leaves it out of the answer
(private, removed), when its owner does not let other sites play it
(`status.embeddable`), while it is a live broadcast or a premiere that has not ended (no
duration yet), and when it has no thumbnail.

**Each video is judged by itself, before anything is written.** `_usable` runs the
model's validators on every item: the thumbnail an `https` address a browser can read,
the duration ISO 8601 and not zero, the date with its offset, the title not empty, no
character PostgreSQL cannot hold. They are what the storefront's schema asks, and a value
it refused would take the whole post's page down. An item that fails, or lacks a field,
gives nothing: one `WARNING` names its id and what is wrong with it, never YouTube's own
text, and the other videos and requests go on.

**The page's caches.** `blog.YouTubeVideo` is in the `blog` surface's `invalidated_by`,
so details that arrive, change or go purge the store's blog pages as a post's save does.
An unchanged row only moves its `fetched_at`, with an `update` that purges nothing.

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

None of them reaches the person saving the post. The first three are the same for every
store and need no one today, so they are never an `ERROR`: the daily run says them in one
`WARNING` a day for the whole platform (`_report_once`, a flag in the public schema's
cache), with Google's reason, and a save says them at `INFO`.

## Personal data, export, staging

The rows hold a video's public details and no customer's data, so a customer's erasure
and data export do not touch them, and the staging anonymiser keeps them
(`NOT_PERSONAL`). A staging copy with no key never refreshes them, and its own daily
purge deletes them when their time is up.

A database backup keeps what was deleted after it was taken: the nightly dumps for a week
and the weekly off-site copies for four, so a video's details stay in the backups for
about five weeks after they left the table. A database restored from one serves none past
their time, and its daily purge deletes them.

## Tests

`tests/unit/core/utils/test_embeds.py` (which videos a text embeds),
`tests/unit/blog/test_youtube_videos.py` (the fetch, the refresh, the purge, every
failure), `tests/integration/blog/post/test_post_videos.py` (the answer, its queries, the
purge of the caches), `tests_mt/test_blog_videos_isolation.py` (two real store schemas).
No test calls YouTube: `tests/utils/youtube.py` holds answers in its shape.
