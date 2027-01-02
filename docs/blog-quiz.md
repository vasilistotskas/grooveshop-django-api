# The quiz of a blog post

A post can hold up to five questions, and a signed-in customer who finishes them can earn loyalty points.
Read this before you change what the quiz pays or what it stores.

| File | What it does |
|---|---|
| `src/blog/models/quiz.py` | `BlogQuizQuestion`, `BlogQuizCompletion` |
| `src/blog/admin/quiz.py` | Writing questions on the post's admin page |
| `src/blog/quiz.py` | Decides the reward |
| `src/blog/data_export.py` | The completions in a customer's data export |

## What is stored

- `BlogQuizQuestion`: the post, its place, and per language the question, two to four options and an
  explanation. `correct_option` is the number of the right one.
- The admin refuses a gap among the options, and a right answer that some language lacks.
- A question may be written in one language only. The other language's page then saves with it empty and
  stores no empty translation (`TranslatableRowForm`, `src/admin/base.py`, for every translated inline).
- `BlogQuizCompletion`: the account, the post, the store's local date and the points. It is written **only
  with the points**, so it holds no one who was not rewarded, and never an answer.

## What the storefront gets

- The post **detail** carries `quiz`: the questions in order, right answers included, empty for a post
  without one. Lists do not carry it.
- The answers are public because the reward is for finishing, and the page stays the same for every visitor.

`POST /api/v1/blog/post/{id}/quiz/complete`, signed in, no body, answers `200 {points, reason}`. It is limited
to 10 a minute per account. `reason` is `null` when `points` were given. A post the caller cannot see is a
`404`, a post without questions a `404` `quiz_not_found`, and a store without the blog a `404`.

## Why a finish pays nothing

The first reason that applies, in this order, is given:

| `reason` | When | A later call may pay |
|---|---|---|
| `already_completed` | This account was rewarded for this post | No |
| `loyalty_off` | The loyalty programme is off | Yes |
| `no_points` | `LOYALTY_QUIZ_POINTS` is 0 (the default) | Yes |
| `unverified_email` | The account has no verified email address | Yes |
| `daily_limit` | `LOYALTY_QUIZ_DAILY_LIMIT` rewards today (default 1, `0` rewards none) | Yes, another day |

The points are a `BONUS` transaction: they add no XP and do not expire. `src/blog/quiz.py` decides under a
lock on the account's row, so two requests at once, for one post or two, pay once. A unique constraint on
(account, post) stands behind it.

## Two ways to earn twice

An account earns once per post, and the daily limit is per account, not per person. These two are accepted,
because they cost more effort than the points are worth and closing them would mean keeping data about
people who left. A store that sets a high amount should know both.

- **Erasing the account and signing up again.** The completions and unspent points go with the account.
  Points already spent are not recovered.
- **A second account with another verified address.** Each verified address is an account of its own.

## Privacy

- The platform's privacy policy says what is kept, on which legal basis and for how long
  (`PRIVACY_QUIZ_REWARDS` in `src/page_config/legal_texts.py`). The text says when it applies.
- A store that wrote its own policy is shown the section in the admin, and the setting's help text says so.
- The data export lists the completions (`blog_quiz_rewards`).
- Erasing the account deletes them and its points. Deleting the post deletes them and leaves the points.
