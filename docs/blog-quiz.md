# The quiz of a blog post

One to five questions inside a post. The code wins over this page.

## What is stored

- `blog.BlogQuizQuestion`: the post, its place, and per language the question,
  two to four options and an explanation. `correct_option` is the number of the
  right one. Written on the post's admin page (`src/blog/admin/quiz.py`), which
  refuses a gap among the options and a right answer some language lacks. A
  question may be written in one language only: the other's page saves with the
  question left empty there, and stores no empty translation
  (`TranslatableRowForm`, `src/admin/base.py`, for every translated inline).
- `blog.BlogQuizCompletion`: the account, the post, the store's local date and
  the points. Written **only with the points**, so it holds no one who was not
  rewarded, and never an answer.

## What the storefront gets

The post **detail** carries `quiz`: the questions in order, right answers
included, empty for a post without one. Lists do not carry it. The answers are
public because the reward is for finishing, and the page stays the same for
every visitor.

`POST /api/v1/blog/post/{id}/quiz/complete`, a signed-in customer, no body.
It answers `200 {points, reason}`: `reason` is `null` when `points` were given.
A post the caller cannot see is a 404, a post without questions a 404
`quiz_not_found`, a store without the blog a 404.

| `reason` | When | A later call may pay |
|---|---|---|
| `already_completed` | this account was rewarded for this post | no |
| `loyalty_off` | the loyalty programme is off | yes |
| `no_points` | `LOYALTY_QUIZ_POINTS` is 0 | yes |
| `unverified_email` | the account has no verified email address | yes |
| `daily_limit` | `LOYALTY_QUIZ_DAILY_LIMIT` rewards today | yes, another day |

The first that applies, in the table's order, is given. The points are a
`BONUS` transaction: they add no XP and do not expire.

`src/blog/quiz.py` decides under a lock on the account's row, so two requests at
once, for one post or two, pay once. A unique constraint on (account, post)
stands behind it.

An account earns once per post, and the daily limit is per account, not per
person. Two ways to earn again for the same post are accepted, because they cost
more effort than the points are worth and closing them would mean keeping data
about people who left:

- **Erasing the account and signing up again.** The completions go with the
  account, and so do its unspent points. Points already spent are not recovered.
- **A second account with another verified address.** Each verified address is an
  account of its own.

A store that sets a high amount should know both.

## Privacy

The platform's privacy policy says what is kept, on which legal basis and for how
long (`PRIVACY_QUIZ_REWARDS` in `src/page_config/legal_texts.py`, revision 14).
It is plain text that says when it applies, not a generated block, so it ships in
the release that adds the setting and stays true for the rows kept after a store
stops giving points. `page_config` migration 0048 adds it to every page still on
the platform's text, before the setting can be turned on. A store that wrote its
own policy is shown the section in the admin, and the setting's description says
so.

The data export lists the completions (`blog_quiz_rewards`). Erasing the account
deletes them and its points; deleting the post deletes them and leaves the points.
