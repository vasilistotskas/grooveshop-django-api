# Blog related posts

The "related posts" block under a post, `GET /api/v1/blog/post/<id>/related_posts`. Read this before you
touch `src/blog/strategies/` or which pages a post's save purges.

It answers up to `RELATED_POSTS_LIMIT` (8) published posts, never the post itself, in the order the strategy
chain ranked them. The storefront caches the answer per store, language and post
(`server/api/blog/posts/[id]/related-posts.get.ts`, `BlogPostRelatedPosts`).

| File | What it does |
|---|---|
| `src/blog/views/post.py` | `BlogPostViewSet.related_posts` |
| `src/blog/strategies/` | The strategies and the weighted chain |
| `src/blog/page_purge.py` | Which storefront pages a save drops |

## The chain

`RELATED_POSTS_STRATEGIES` (`src/settings/domain.py`) lists the strategies, closest match first, each with a
weight:

| Order | Strategy | Weight | Finds |
|---|---|---|---|
| 1 | `SharedTermsRelatedPostsStrategy` | 1.0 | The post's category, ranked by the words their titles share with the post's title |
| 2 | `DefaultRelatedPostsStrategy` | 0.6 | The post's category, newest first |
| 3 | `TagBasedRelatedPostsStrategy` | 0.4 | Posts sharing a tag, newest first |

`WeightedRelatedPostsStrategy` (`weighted_related_posts_strategy.py`) asks each strategy once, for ids
(`RelatedPostsStrategy.related_ids`).

1. In chain order, each strategy gets its weight's share of the limit.
2. The chain then fills what is left, in the same order.

The answer keeps that order, so it is never sorted by date: the first strategy is the closest match. The
number of queries does not depend on what the strategies find
(`tests/integration/blog/post/test_related_posts_query_cost.py`).

## Shared words

`ranked_by_shared_terms` (`shared_terms_related_posts_strategy.py`):

1. Reads the titles of the store's `RELATED_POSTS_CANDIDATES` (500) newest published posts in the request's
   language, across every category.
2. Lets Postgres turn each title into words with the language's text search configuration
   (`TEXT_SEARCH_CONFIGS`: lower case, accents off, stemming).
3. Weighs each word by its rarity over that corpus (BM25's inverse document frequency).
4. Scores the posts of the post's own category by the summed weight of the words they share with it. Equal
   scores are newest first, and a post that shares no word is left out.

A post with no category gets nothing from this strategy. Common words («πώς», «στο») weigh little, so no
stop-word list is needed.

Three choices to keep:

- **Titles only**, because the filler words of subtitles pull in unrelated posts.
- **Rarity over the whole store**, because within one category filler words can outweigh the topic word.
- **Postgres, not Meilisearch**, because a search query keeps at least one of its words required, and the
  rarest word of a post's own title is usually one only that post has.

The comparison is lexical. Semantic similarity is not built
([recommendations-engine.md](recommendations-engine.md) §6); when it is, it joins this strategy in the chain.

## When a post changes

The storefront keeps every rendered blog page. A save of a post drops only the pages that show it (the
`blog_posts` surface, `src/blog/page_purge.py`):

- the lists of posts and the post's own page;
- the pages of the posts of its category or with one of its tags, where the chain can put it;
- the pages of its series.

**A new strategy that relates posts by anything else adds it to `pages_showing`.**
`tests/integration/blog/post/test_page_purge.py` asks the configured chain about each of its posts and fails
for a page the rule misses.

These purge the whole blog (the `blog` surface), because the old neighbours are not known:

- a post moved to another category or series, or a comment moved to another post;
- a tag taken off, a delete, a bulk write;
- any change to a category, an author, a tag or a series;
- a save whose pages could not be worked out.

## When it fails

Every strategy reads the same database the endpoint already needs and no other service, so no strategy
declines on its own. If the database fails, the request fails.
