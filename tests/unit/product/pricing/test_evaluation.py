"""The EU Omnibus rule, case by case.

``evaluate_reduction`` is pure, so every clause of the statute is
asserted against hand-built spells with no database. Days are counted
from ``NOW``: ``day(-20)`` is twenty days ago.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from product.pricing.evaluation import (
    OfferSpell,
    PriceSpell,
    ReductionEpisode,
    announced_discount_percent,
    evaluate_reduction,
    prior_price_with_offer,
)

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def day(offset: int) -> datetime:
    return NOW + timedelta(days=offset)


def spell(
    price: str, start: int, end: int | None = None, *, on_sale: bool = True
) -> PriceSpell:
    return PriceSpell(
        Decimal(price), day(start), None if end is None else day(end), on_sale
    )


def hidden(price: str, start: int, end: int | None = None) -> PriceSpell:
    return spell(price, start, end, on_sale=False)


def offer(
    price: str, start: int, end: int | None = None, *, after: int | None = None
) -> OfferSpell:
    """One that began on its first day, or some day after *after*."""
    return OfferSpell(
        Decimal(price),
        day(start),
        None if end is None else day(end),
        day(start if after is None else after),
    )


def evaluate(spells, *, offers=(), now=NOW, is_reduction=True, episode=None):
    return evaluate_reduction(
        spells=spells,
        offers=offers,
        is_reduction=is_reduction,
        episode=episode,
        now=now,
    )


class TestReference:
    def test_no_reduction_means_no_episode(self):
        spells = [spell("100", -90, 0), spell("80", 0)]

        assert evaluate(spells, is_reduction=False) is None

    def test_reference_is_the_lowest_price_of_the_30_days_before(self):
        spells = [
            spell("120", -90, -25),
            spell("90", -25, -20),
            spell("100", -20, 0),
            spell("80", 0),
        ]

        episode = evaluate(spells)

        assert episode == ReductionEpisode(NOW, Decimal(90))

    def test_a_lower_price_older_than_30_days_is_ignored(self):
        spells = [
            spell("50", -90, -31),
            spell("100", -31, 0),
            spell("80", 0),
        ]

        episode = evaluate(spells)

        assert episode is not None
        assert episode.prior_price == Decimal(100)

    def test_the_reduction_s_own_price_is_not_its_reference(self):
        # The new spell starts at ``now``: the window is [now-30d, now).
        spells = [spell("100", -90, 0), spell("100", 0)]

        assert evaluate(spells) is None

    def test_a_price_not_below_the_30_day_low_is_no_reduction(self):
        spells = [
            spell("90", -90, -10),
            spell("70", -10, 0),
            spell("80", 0),
        ]

        assert evaluate(spells) is None

    def test_reference_is_frozen_at_the_start(self):
        spells = [spell("100", -90, 0), spell("80", 0)]
        episode = evaluate(spells)

        later = NOW + timedelta(days=45)
        again = evaluate(spells, now=later, episode=episode)

        assert again == episode
        assert again.prior_price == Decimal(100)

    def test_reevaluating_an_unchanged_episode_is_idempotent(self):
        spells = [spell("100", -90, 0), spell("80", 0)]
        episode = evaluate(spells)

        assert evaluate(spells, episode=episode) == episode


class TestWholeDays:
    """The reference period starts with its first day, in Athens."""

    #: 1 June, 01:30 in Athens: 31 May, 22:30 UTC.
    start = datetime(2026, 5, 31, 22, 30, tzinfo=UTC)
    #: The 30 days before it reach back to 2 May, 01:30 in Athens.
    first_day = datetime(2026, 5, 1, 21, 0, tzinfo=UTC)

    @pytest.mark.parametrize(
        ("ended", "prior"),
        [
            (timedelta(minutes=1), Decimal(70)),
            (timedelta(0), Decimal(100)),
            (timedelta(minutes=-1), Decimal(100)),
        ],
    )
    def test_a_price_of_its_first_day_counts(self, ended, prior):
        change = self.first_day + ended
        spells = [
            PriceSpell(Decimal(70), day(-300), change, True),
            PriceSpell(Decimal(100), change, self.start, True),
            PriceSpell(Decimal(60), self.start, None, True),
        ]

        assert evaluate(spells, now=self.start) == ReductionEpisode(
            self.start, prior
        )


class TestYoungProducts:
    def test_a_product_on_sale_for_under_30_days_announces_nothing(self):
        spells = [spell("100", -10, 0), spell("80", 0)]

        episode = evaluate(spells)

        assert episode == ReductionEpisode(NOW, None)

    def test_exactly_30_days_on_sale_may_announce(self):
        spells = [spell("100", -30, 0), spell("80", 0)]

        episode = evaluate(spells)

        assert episode is not None
        assert episode.prior_price == Decimal(100)

    def test_a_reduction_that_started_young_stays_silent_when_it_ages(self):
        spells = [spell("100", -10, 0), spell("80", 0)]
        episode = evaluate(spells)

        later = NOW + timedelta(days=40)
        again = evaluate(spells, now=later, episode=episode)

        assert again == ReductionEpisode(NOW, None)


class TestProgressiveReductions:
    def _first_reduction(self):
        spells = [spell("100", -90, 0), spell("80", 0)]
        return spells, evaluate(spells)

    def test_a_further_drop_within_60_days_keeps_the_reference(self):
        _spells, episode = self._first_reduction()
        spells = [
            spell("100", -90, 0),
            spell("80", 0, 30),
            spell("70", 30),
        ]

        again = evaluate(spells, now=day(30), episode=episode)

        assert again == ReductionEpisode(NOW, Decimal(100))
        assert announced_discount_percent(again.prior_price, Decimal(70)) == 30

    def test_a_drop_after_60_days_re_anchors(self):
        _spells, episode = self._first_reduction()
        spells = [
            spell("100", -90, 0),
            spell("80", 0, 61),
            spell("70", 61),
        ]

        again = evaluate(spells, now=day(61), episode=episode)

        # The new reference is the lowest price of the 30 days before the
        # new drop: the 80 the product has been at since the first one.
        assert again == ReductionEpisode(day(61), Decimal(80))

    def test_the_60_days_run_from_the_first_reduction_not_the_last(self):
        spells = [
            spell("100", -90, 0),
            spell("80", 0, 40),
            spell("70", 40, 70),
            spell("60", 70),
        ]
        episode = ReductionEpisode(NOW, Decimal(100))

        again = evaluate(spells, now=day(70), episode=episode)

        assert again is not None
        assert again.started_at == day(70)
        assert again.prior_price == Decimal(70)

    def test_any_increase_breaks_the_chain(self):
        _spells, episode = self._first_reduction()
        spells = [
            spell("100", -90, 0),
            spell("80", 0, 10),
            spell("90", 10),
        ]

        again = evaluate(spells, now=day(10), episode=episode)

        # 90 is not below the 80 of the last 30 days: nothing to announce.
        assert again is None

    def test_a_drop_after_an_increase_is_a_new_reduction(self):
        spells = [
            spell("100", -90, 0),
            spell("80", 0, 10),
            spell("90", 10, 20),
            spell("70", 20),
        ]

        again = evaluate(spells, now=day(20), episode=None)

        # The reference is the 80 of ten days ago, not the original 100,
        # although the first reduction is only 20 days old.
        assert again == ReductionEpisode(day(20), Decimal(80))

    def test_a_price_reaching_the_reference_ends_the_episode(self):
        spells = [spell("100", -90, -5), spell("100", -5)]
        episode = ReductionEpisode(day(-40), Decimal(100))

        assert evaluate(spells, episode=episode) is None


class TestInterruption:
    def test_a_reduction_that_stops_ends_the_episode(self):
        spells = [spell("100", -90, 0), spell("80", 0, 5), spell("100", 5)]
        episode = ReductionEpisode(NOW, Decimal(100))

        assert (
            evaluate(spells, now=day(5), is_reduction=False, episode=episode)
            is None
        )

    def test_the_next_reduction_gets_a_new_reference(self):
        # First reduction: days 0-5 at 80. The second one starts on day
        # 40, so the 80 is outside its 30-day window and the reference is
        # the 100 in between.
        spells = [
            spell("100", -90, 0),
            spell("80", 0, 5),
            spell("100", 5, 40),
            spell("75", 40),
        ]

        episode = evaluate(spells, now=day(40), episode=None)

        assert episode == ReductionEpisode(day(40), Decimal(100))

    def test_a_quick_comeback_is_measured_against_the_earlier_reduction(self):
        spells = [
            spell("100", -90, 0),
            spell("80", 0, 5),
            spell("100", 5, 10),
            spell("80", 10),
        ]

        # The 80 of five days ago is inside the window, so 80 is not a
        # reduction from it.
        assert evaluate(spells, now=day(10), episode=None) is None


class TestOffSale:
    """The spells of a product that was hidden or deleted for a while."""

    def test_a_price_nobody_was_offered_is_not_the_reference(self):
        spells = [spell("12.40", -70, -10), hidden("24.80", -10, 0)]

        episode = evaluate([*spells, spell("9.92", 0)])

        assert episode == ReductionEpisode(NOW, Decimal("12.40"))

    def test_a_lower_price_nobody_was_offered_does_not_count_either(self):
        spells = [spell("100", -70, -10), hidden("50", -10, 0), spell("80", 0)]

        assert evaluate(spells) == ReductionEpisode(NOW, Decimal(100))

    def test_the_30_days_are_counted_over_the_time_on_sale(self):
        # 25 days on sale since the 90: the 30 reach back into it, though
        # it ended 35 days ago.
        spells = [
            spell("90", -90, -35),
            spell("100", -35, -10),
            hidden("100", -10, 0),
            spell("80", 0),
        ]

        assert evaluate(spells) == ReductionEpisode(NOW, Decimal(90))

    def test_a_price_before_the_30_days_on_sale_is_ignored(self):
        spells = [
            spell("90", -90, -41),
            spell("100", -41, -10),
            hidden("100", -10, 0),
            spell("80", 0),
        ]

        assert evaluate(spells) == ReductionEpisode(NOW, Decimal(100))

    @pytest.mark.parametrize(
        ("days_off", "prior"), [(29, Decimal(100)), (30, None), (400, None)]
    )
    def test_nothing_is_announced_after_30_days_off_sale(self, days_off, prior):
        spells = [
            spell("100", -500, -days_off),
            hidden("200", -days_off, 0),
            spell("80", 0),
        ]

        assert evaluate(spells) == ReductionEpisode(NOW, prior)

    @pytest.mark.parametrize(
        ("days_on", "prior"), [(9, None), (10, Decimal(100))]
    )
    def test_less_than_30_days_on_sale_in_all_announces_nothing(
        self, days_on, prior
    ):
        spells = [
            spell("100", -60, -40),
            hidden("100", -40, -days_on),
            spell("100", -days_on, 0),
            spell("80", 0),
        ]

        assert evaluate(spells) == ReductionEpisode(NOW, prior)

    def test_a_product_never_offered_announces_nothing(self):
        spells = [hidden("100", -60, 0), spell("80", 0)]

        assert evaluate(spells) == ReductionEpisode(NOW, None)

    def test_no_reduction_starts_off_sale(self):
        spells = [spell("100", -90, -5), hidden("100", -5, 0), hidden("80", 0)]

        assert evaluate(spells) is None


class TestReductionOverTimeOffSale:
    episode = ReductionEpisode(day(-50), Decimal(100))
    before = (spell("100", -90, -50),)

    def test_a_short_break_at_the_same_price_keeps_it(self):
        spells = [
            *self.before,
            spell("80", -50, -5),
            hidden("80", -5, 0),
            spell("80", 0),
        ]

        assert evaluate(spells, episode=self.episode) == self.episode

    def test_it_waits_for_the_return_while_off_sale(self):
        spells = [*self.before, spell("80", -50, -5), hidden("80", -5)]

        assert evaluate(spells, episode=self.episode) == self.episode

    @pytest.mark.parametrize("price", ["85", "100", "300", "40"])
    @pytest.mark.parametrize("is_reduction", [True, False])
    def test_a_price_it_has_off_sale_is_not_announced_and_changes_nothing(
        self, price, is_reduction
    ):
        off = [
            *self.before,
            spell("80", -50, -5),
            hidden("80", -5, -3),
            hidden(price, -3),
        ]
        back = [*off[:-1], hidden(price, -3, 0), spell("80", 0)]

        withheld = evaluate(
            off, episode=self.episode, is_reduction=is_reduction
        )

        # The page of a sold-out product is open and shows that price.
        assert withheld == ReductionEpisode(self.episode.started_at, None)
        assert evaluate(back, episode=withheld) == self.episode

    @pytest.mark.parametrize("days_off", [30, 45])
    def test_30_days_off_sale_end_it(self, days_off):
        off = [
            *self.before,
            spell("80", -50, -days_off),
            hidden("80", -days_off, -10),
            hidden("85", -10),
        ]
        back = [*off[:-1], hidden("85", -10, 0), spell("80", 0)]

        assert evaluate(off, episode=self.episode) is None
        assert evaluate(back, episode=self.episode) == ReductionEpisode(
            NOW, None
        )

    def test_a_lower_price_after_a_break_is_a_new_reduction(self):
        spells = [
            *self.before,
            spell("80", -50, -5),
            hidden("80", -5, 0),
            spell("60", 0),
        ]

        assert evaluate(spells, episode=self.episode) == ReductionEpisode(
            NOW, Decimal(80)
        )

    def test_a_cut_made_off_sale_is_a_lower_price_after_a_break_too(self):
        # The save that hides the product cuts its price: shoppers saw 80,
        # then 60.
        spells = [
            *self.before,
            spell("80", -50, -5),
            hidden("60", -5, 0),
            spell("60", 0),
        ]

        assert evaluate(spells, episode=self.episode) == ReductionEpisode(
            NOW, Decimal(80)
        )

    def test_a_higher_price_after_a_break_ends_it(self):
        spells = [
            *self.before,
            spell("80", -50, -5),
            hidden("80", -5, 0),
            spell("90", 0),
        ]

        assert evaluate(spells, episode=self.episode) is None

    def test_a_drop_after_a_break_that_ended_keeps_the_60_days(self):
        spells = [
            *self.before,
            spell("80", -50, -20),
            hidden("80", -20, -15),
            spell("80", -15, 0),
            spell("60", 0),
        ]

        assert evaluate(spells, episode=self.episode) == self.episode


class TestAnnouncedPercent:
    @pytest.mark.parametrize(
        ("prior", "current", "expected"),
        [
            ("100", "80", 20),
            ("100", "79.99", 20),
            ("100", "80.01", 19),
            ("100", "99.99", 0),
            ("19.90", "15.92", 20),
            ("100", "100", None),
            ("100", "120", None),
            ("0", "0", None),
        ],
    )
    def test_floor_of_the_drop_from_the_prior_price(
        self, prior, current, expected
    ):
        assert (
            announced_discount_percent(Decimal(prior), Decimal(current))
            == expected
        )

    def test_nothing_is_announced_without_a_prior_price(self):
        assert announced_discount_percent(None, Decimal(80)) is None
        assert announced_discount_percent(Decimal(100), None) is None


class TestALowerPriceEverybodyWasOffered:
    """``offers``: what a page did not show, and the reference still counts."""

    SPELLS = (spell("100", -90, 0), spell("80", 0))

    @pytest.mark.parametrize(
        ("offers", "prior"),
        [
            ([offer("90", -10, -5)], "90"),
            ([offer("90", -10)], "90"),
            ([offer("85", -20, -15), offer("90", -10)], "85"),
            # It ended on the first of the 30 days, or before them.
            ([offer("90", -60, -30)], "90"),
            ([offer("90", -60, -31)], "100"),
            # It began with the reduction.
            ([offer("70", 0)], "100"),
        ],
    )
    def test_is_the_reference_when_it_ran_in_the_30_days(self, offers, prior):
        assert evaluate(self.SPELLS, offers=offers) == ReductionEpisode(
            NOW, Decimal(prior)
        )

    @pytest.mark.parametrize("price", ["80", "75"])
    def test_at_or_below_the_new_price_leaves_nothing_to_announce(self, price):
        assert evaluate(self.SPELLS, offers=[offer(price, -10, -5)]) is None

    def test_does_not_move_a_reduction_in_force(self):
        started = ReductionEpisode(day(-20), Decimal(100))
        spells = [spell("100", -90, -20), spell("80", -20)]

        episode = evaluate(spells, offers=[offer("60", -10)], episode=started)

        assert episode == started

    def test_the_reference_given_back_after_a_sell_out_counts_it(self):
        """Withheld while sold out at another price, it is worked out again
        from the days before the start, with what was offered in them."""
        spells = [
            spell("100", -90, -20),
            spell("80", -20, -5),
            hidden("120", -5, 0),
            spell("80", 0),
        ]

        episode = evaluate(
            spells,
            offers=[offer("90", -30, -25), offer("60", -10, -5)],
            episode=ReductionEpisode(day(-20), None),
        )

        assert episode == ReductionEpisode(day(-20), Decimal(90))

    def test_makes_no_product_old_enough(self):
        spells = [spell("100", -20, 0), spell("80", 0)]

        assert evaluate(
            spells, offers=[offer("90", -20, 0)]
        ) == ReductionEpisode(NOW, None)


class TestADeeperReductionAfterAnOffer:
    """20% off since day -20, against 100; it goes deeper now. What everybody
    was offered meanwhile decides whether it is still one reduction."""

    BEFORE = (spell("100", -90, -20), spell("80", -20, 0))
    FIRST = ReductionEpisode(day(-20), Decimal(100))

    def deeper(self, *offers, to="70", now=NOW):
        return evaluate(
            [*self.BEFORE, spell(to, 0)],
            offers=offers,
            episode=self.FIRST,
            now=now,
        )

    def test_one_that_ended_makes_it_a_new_one(self):
        assert self.deeper(offer("75", -10, -5)) == ReductionEpisode(
            NOW, Decimal(75)
        )
        assert self.deeper(offer("60", -10, -5)) is None

    def test_one_that_ends_with_it_does_too(self):
        assert self.deeper(offer("60", -10, 0)) is None

    def test_one_that_gave_less_later_does_too(self):
        assert (
            self.deeper(
                offer("50", -10, -5), offer("60", -5, 0), offer("52", 0)
            )
            is None
        )

    def test_one_that_still_runs_does_not(self):
        assert self.deeper(offer("60", -10, 0), offer("52", 0)) == self.FIRST

    def test_one_the_page_took_over_does_not(self):
        assert self.deeper(offer("70", -10, 0)) == self.FIRST

    def test_one_from_before_the_reduction_does_not(self):
        assert self.deeper(offer("60", -30, -20)) == self.FIRST
        assert self.deeper(offer("60", -30, -25)) == self.FIRST

    def test_one_that_ended_leaves_an_unchanged_one_alone(self):
        spells = [spell("100", -90, -20), spell("80", -20)]

        assert (
            evaluate(spells, offers=[offer("60", -10, -5)], episode=self.FIRST)
            == self.FIRST
        )

    def test_what_is_recorded_later_does_not_move_it(self):
        """The backfill adds an offer that ended before a drop of the past."""
        assert self.deeper(offer("60", -10, -5), now=day(1)) == self.FIRST

    def test_time_off_sale_is_no_rise(self):
        """While it was off sale nobody was offered anything."""
        spells = [
            spell("100", -90, -20),
            spell("80", -20, -10),
            hidden("80", -10, -8),
            spell("80", -8, 0),
            spell("70", 0),
        ]

        assert (
            evaluate(
                spells,
                offers=[
                    offer("60", -15, -10),
                    offer("60", -8, 0),
                    offer("52", 0),
                ],
                episode=self.FIRST,
            )
            == self.FIRST
        )


class TestTheEarlierPriceOfAnOffer:
    """The page says 100, and an offer gives the lowest price now."""

    PAGE = (spell("100", -200),)

    def prior(self, *offers, spells=PAGE):
        return prior_price_with_offer(spells=spells, offers=offers, now=NOW)

    def test_is_the_page_s_when_nothing_was_cheaper(self):
        assert self.prior(offer("80", -10)) == Decimal(100)

    def test_is_none_without_an_offer(self):
        assert self.prior() is None
        assert self.prior(offer("80", -10, -1)) is None
        assert prior_price_with_offer(spells=[], offers=[], now=NOW) is None

    def test_is_the_lowest_of_the_30_days_before_it_began(self):
        spells = [
            spell("100", -200, -45),
            spell("90", -45, -35),
            spell("100", -35),
        ]

        assert self.prior(offer("80", -10), spells=spells) == Decimal(90)
        assert self.prior(offer("80", -1), spells=spells) == Decimal(100)

    def test_counts_from_the_last_moment_it_is_known_not_to_have_run(self):
        """It began some day after the 10th before: the 90 of the 35th is in
        the 30 days of one of them."""
        spells = [
            spell("100", -200, -45),
            spell("90", -45, -35),
            spell("100", -35),
        ]

        assert self.prior(offer("80", -1, after=-10), spells=spells) == Decimal(
            90
        )

    def test_counts_every_price_since_that_moment(self):
        spells = [
            spell("100", -200, -5),
            spell("85", -5, -4),
            spell("100", -4),
        ]

        assert self.prior(offer("80", -1, after=-9), spells=spells) == Decimal(
            85
        )
        assert (
            self.prior(offer("80", -5, -4), offer("80", -1, after=-9)) is None
        )

    def test_is_none_when_nothing_says_since_when_it_runs(self):
        unknown = OfferSpell(Decimal(80), day(-10), None, None)

        assert self.prior(unknown) is None

    def test_a_further_drop_does_not_say_it_either(self):
        unknown = OfferSpell(Decimal(80), day(-10), day(-5), None)

        assert self.prior(unknown, offer("70", -5)) is None

    def test_a_further_drop_keeps_it(self):
        assert self.prior(offer("90", -10, -5), offer("80", -5)) == Decimal(100)

    def test_a_rise_begins_it_anew(self):
        assert self.prior(offer("70", -10, -5), offer("80", -5)) is None

    def test_a_day_without_an_offer_begins_it_anew(self):
        assert self.prior(offer("90", -10, -6), offer("80", -5)) == Decimal(90)

    @pytest.mark.parametrize(("dropped", "earlier"), [(-40, 100), (-39, 90)])
    def test_a_drop_keeps_it_for_60_days(self, dropped, earlier):
        assert self.prior(
            offer("90", -100, dropped), offer("80", dropped)
        ) == Decimal(earlier)

    @pytest.mark.parametrize(("back", "earlier"), [(-41, 100), (-40, None)])
    def test_30_days_off_sale_end_it(self, back, earlier):
        spells = [
            spell("100", -200, -70),
            hidden("100", -70, back),
            spell("100", back),
        ]

        found = self.prior(
            offer("80", -90, -70), offer("80", back), spells=spells
        )

        assert found == earlier

    def test_a_drop_across_time_off_sale_begins_it_anew(self):
        spells = [
            spell("100", -200, -20),
            hidden("100", -20, -15),
            spell("100", -15),
        ]

        assert self.prior(
            offer("90", -40, -20), offer("80", -15), spells=spells
        ) == Decimal(90)

    def test_begins_as_shoppers_can_buy_at_it(self):
        """Not on sale at any moment of the 30 days before."""
        spells = [
            spell("100", -200, -33),
            hidden("100", -33, -2),
            spell("100", -2),
        ]

        assert self.prior(offer("80", -2), spells=spells) is None

    def test_the_page_s_own_drop_before_it_is_no_part_of_it(self):
        spells = [spell("100", -200, -20), spell("90", -20)]

        assert self.prior(offer("88", -10), spells=spells) == Decimal(90)
