"""What an import does with a picture, a site or an address that would hold
up the others, and how much it takes."""

from __future__ import annotations

import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from billiard.exceptions import SoftTimeLimitExceeded
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from PIL import ImageFile

from core.net.safe_fetch import (
    FetchBusyError,
    FetchStatusError,
    FetchTemporaryError,
    ResponseTooLargeError,
)
from core.utils import disk
from order import confirmation_documents
from order.withdrawals.model_form import MODEL_WITHDRAWAL_FORMS
from product.catalogue import fetching, imports, pauses
from product.catalogue.imports import NotItsTurn, NotNow
from product.models import CatalogueImport, CatalogueJob
from tests.integration.product.catalogue.sites import (
    A,
    B,
    C,
    file_of,
    image,
    of,
    picture,
)
from tests.integration.product.catalogue.test_import_apply import (
    product as plain_product,
)
from tests.integration.product.catalogue.uploads import (
    apply_all,
    apply_the_rest,
    csv_file,
    rows_of,
    told,
    undo_of,
    undone,
    uploaded,
)
from tests.utils.concurrency import lock_held_elsewhere

pytestmark = pytest.mark.usefixtures("media")


def became(this: CatalogueImport) -> list[tuple[str, str]]:
    return list(this.pictures.order_by("pk").values_list("state", "why"))


def begun(owner, content: bytes, **choices) -> CatalogueImport:
    """An import whose rows are applied, its pictures next."""
    this = uploaded(owner, content, **choices)
    imports.start_applying(
        this.job_id, owner, skip_errors=False, may_set_cost=False
    )
    assert imports.apply_chunk(this.job_id) is True
    return this


class TestAnAddressThatIsNone:
    @pytest.mark.parametrize(
        "address",
        ["http://[bad/x.png", "http://[::1/x.png", "https://a℀b.gr/x.png"],
    )
    def test_it_costs_that_picture_alone(self, owner, cup, sites, address):
        this = uploaded(owner, file_of(f"{address} | {A}"))

        assert this.job.status == "REVIEW"
        [row] = rows_of(this)
        assert ("images", "Picture 1: This is not a web address.") in told(row)
        apply_all(this, owner)
        assert of(cup) == [(A, True)]

    @pytest.mark.parametrize(
        "name", ["uploads/../../other/x.png", "private/x.png", "x.png"]
    )
    def test_only_an_upload_of_the_store_is_its_own_file(
        self, owner, cup, sites, name
    ):
        """What else is in the store's folder is asked for as any address."""
        address = (
            f"https://static.example.com/media/{connection.schema_name}/{name}"
        )

        with mock.patch(
            "product.catalogue.pictures.default_storage.exists",
            return_value=True,
        ):
            this = apply_all(uploaded(owner, file_of(address)), owner)

        assert sites.asked == [address]
        assert became(this)[0][0] == "FAILED"

    def test_a_missing_own_file_names_its_site_in_the_preview(
        self, owner, cup, sites
    ):
        """It is fetched from there."""
        address = (
            f"https://evil.example.net/media/{connection.schema_name}/"
            "uploads/none.png"
        )

        this = uploaded(owner, file_of(address))

        assert [each["text"] for each in this.notices] == [
            "Pictures are fetched from: evil.example.net (1)."
        ]


class TestAPictureThatEndsTheWork:
    @pytest.fixture
    def this(self, owner, cup, sites, settings) -> CatalogueImport:
        settings.CATALOGUE_IMPORT_PICTURES_AT_ONCE = 1
        return begun(owner, file_of(f"{A} | {B} | {C}"))

    @pytest.fixture
    def ends_at_a(self, monkeypatch):
        """The work of A ends the worker, or its time."""
        real = fetching._prepared

        def prepared(one, fetched):
            if one.address == A:
                raise error
            return real(one, fetched)

        error: BaseException = SystemExit()

        def with_error(given: BaseException) -> None:
            nonlocal error
            error = given
            monkeypatch.setattr(fetching, "_prepared", prepared)

        return with_error

    @pytest.mark.parametrize("error", [SystemExit(), SoftTimeLimitExceeded()])
    def test_it_is_begun_twice_and_the_others_come(
        self, this, cup, sites, ends_at_a, error
    ):
        ends_at_a(error)
        for _death in range(2):
            with pytest.raises(type(error)):
                apply_the_rest(this)

        apply_the_rest(this)

        assert became(this) == [
            ("FAILED", "Something went wrong with this picture."),
            ("ADDED", ""),
            ("ADDED", ""),
        ]
        assert of(cup) == [(B, True), (C, False)]
        assert sites.asked == [A, B, C, A]
        assert CatalogueJob.objects.get(pk=this.job_id).status == "DONE"

    def test_many_of_them_in_a_row_do_not_end_the_import(
        self, owner, sites, settings, monkeypatch
    ):
        """Each death is a try that was counted, so the import moved."""
        settings.CATALOGUE_IMPORT_PICTURES_AT_ONCE = 1
        rows = []
        for number in range(10):
            plain_product(f"p{number}")
            address = f"https://img.example.com/{number}.png"
            sites.there[address] = picture(size=10 + number)
            rows.append([f"p{number}", address])
        this = begun(owner, csv_file(["sku", "images"], *rows))
        real = fetching._prepared

        def prepared(one, fetched):
            if one.row.number <= 9:
                raise SystemExit
            return real(one, fetched)

        monkeypatch.setattr(fetching, "_prepared", prepared)
        for _death in range(16):
            with pytest.raises(SystemExit):
                apply_the_rest(this)
            CatalogueJob.objects.filter(pk=this.job_id).update(
                updated_at=timezone.now()
                - imports.STALLED_AFTER
                - timedelta(seconds=1)
            )
            assert imports.stalled() == [(this.job_id, "APPLYING")]
        apply_the_rest(this)

        assert [state for state, _why in became(this)] == [
            *["FAILED"] * 8,
            "ADDED",
            "ADDED",
        ]
        assert CatalogueJob.objects.get(pk=this.job_id).status == "DONE"

    def test_a_person_can_have_it_tried_again(
        self, this, cup, ends_at_a, monkeypatch
    ):
        ends_at_a(SystemExit())
        for _death in range(2):
            with pytest.raises(SystemExit):
                apply_the_rest(this)
        apply_the_rest(this)
        monkeypatch.undo()
        with mock.patch.object(
            fetching,
            "safe_fetch",
            return_value=SimpleNamespace(content=picture("red")),
        ):
            imports.go_on_with_pictures(this.job_id)
            apply_the_rest(this)

        assert became(this)[0] == ("ADDED", "")

    def test_the_time_is_looked_at_after_each_picture(
        self, owner, cup, sites, settings, monkeypatch
    ):
        settings.CATALOGUE_IMPORT_PICTURES_AT_ONCE = 3
        settings.CATALOGUE_IMPORT_PICTURES_AT_ONCE_OF_SITE = 3
        this = begun(owner, file_of(f"{A} | {B} | {C}"))
        now = [0.0]
        real = fetching._store

        def slow(*args):
            now[0] += fetching.CHUNK_SECONDS
            return real(*args)

        monkeypatch.setattr(fetching, "_store", slow)
        with (
            mock.patch.object(fetching.time, "monotonic", lambda: now[0]),
            pytest.raises(NotItsTurn),
        ):
            imports.apply_chunk(this.job_id)

        assert [state for state, _why in became(this)] == [
            "ADDED",
            "WAITING",
            "WAITING",
        ]

    def test_the_work_has_the_memory_of_a_check(self, this, settings):
        settings.CATALOGUE_IMPORT_MAX_MEMORY_BYTES = 123
        with mock.patch.object(
            fetching, "at_most_more", side_effect=MemoryError
        ) as ceiling:
            apply_the_rest(this)

        assert ceiling.call_args_list == [mock.call(123)] * 3
        assert set(became(this)) == {
            ("FAILED", "The picture is too large to be worked on.")
        }


class TestHowMuchAnImportDownloads:
    def test_all_that_came_counts(self, owner, cup, sites):
        """What was no picture, what was there and what was cut off too."""
        page = b"<html>" + b"x" * 500
        too_large = ResponseTooLargeError("x")
        too_large.received = 7_000
        sites.there |= {A: page, B: picture("red"), C: too_large}
        old = image(cup, is_main=True)
        old.source_sha256 = fetching.hashlib.sha256(picture("red")).hexdigest()
        old.save()

        this = apply_all(uploaded(owner, file_of(f"{A} | {B} | {C}")), owner)

        assert [state for state, _why in became(this)] == [
            "FAILED",
            "THERE",
            "FAILED",
        ]
        assert this.pictures_bytes == len(page) + len(picture("red")) + 7_000

    def test_with_the_limit_met_nothing_more_is_asked_for(
        self, owner, cup, sites, settings
    ):
        settings.CATALOGUE_IMPORT_PICTURES_AT_ONCE = 1
        settings.CATALOGUE_IMPORT_MAX_PICTURES_BYTES = 1024**2
        own = image(plain_product("other"))
        sites.there[A] = b"x" * (1024**2 + 1)

        this = apply_all(
            uploaded(owner, file_of(f"{A} | {B} | {own.image.url}")), owner
        )

        why = (
            "One import downloads at most 1 MB of pictures. Import the rest "
            "with another file."
        )
        assert became(this) == [("FAILED", why)] * 2 + [("ADDED", "")]
        assert sites.asked == [A]
        # No button that could never bring one.
        assert this.can_go_on_with_pictures is False
        with pytest.raises(NotNow, match="no pictures to try again"):
            imports.go_on_with_pictures(this.job_id)

    def test_a_file_of_the_store_can_still_be_tried_again(
        self, owner, cup, sites, settings
    ):
        settings.CATALOGUE_IMPORT_PICTURES_AT_ONCE = 1
        settings.CATALOGUE_IMPORT_MAX_PICTURES_BYTES = 10
        own = image(plain_product("other"))
        with mock.patch.object(
            fetching, "_stored_already", side_effect=IndexError
        ):
            this = apply_all(
                uploaded(owner, file_of(f"{A} | {own.image.url}")), owner
            )
        assert [state for state, _why in became(this)] == ["FAILED"] * 2

        imports.go_on_with_pictures(this.job_id)
        apply_the_rest(this)

        assert [state for state, _why in became(this)] == ["FAILED", "ADDED"]


SILENT = (
    "Its site does not answer, or wants fewer requests. Try the missing "
    "pictures again later."
)


class TestASiteThatWantsToBeLeftAlone:
    @pytest.fixture
    def many(self, owner, sites) -> CatalogueImport:
        """Twenty pictures of one site, each of its own product, and one of
        another."""
        rows = []
        for number in range(20):
            plain_product(f"p{number}")
            rows.append(
                [f"p{number}", f"https://shop.example.com/{number}.png"]
            )
        plain_product("cup")
        return begun(owner, csv_file(["sku", "images"], *rows, ["cup", A]))

    @pytest.fixture
    def answers(self, sites):
        def with_error(error: Exception) -> None:
            for number in range(20):
                sites.there[f"https://shop.example.com/{number}.png"] = error

        return with_error

    def asked_of_shop(self, sites) -> int:
        return sum(
            url.startswith("https://shop.example.com/") for url in sites.asked
        )

    def test_one_that_says_so_is_not_asked_again_before_its_pause(
        self, many, sites, answers
    ):
        answers(FetchBusyError("x"))

        with pytest.raises(NotItsTurn) as later:
            imports.apply_chunk(many.job_id)

        # The two that were asked at once; the other site went on.
        assert self.asked_of_shop(sites) == 2
        assert A in sites.asked
        minute = timedelta(minutes=1)
        assert minute - timedelta(seconds=20) < later.value.again_after
        assert later.value.again_after <= minute
        assert later.value.again_after < imports.STALLED_AFTER

        with pytest.raises(NotItsTurn):
            imports.apply_chunk(many.job_id)
        assert self.asked_of_shop(sites) == 2

    def test_one_that_does_not_answer_gets_one_after_a_few(
        self, many, sites, answers
    ):
        answers(FetchTemporaryError("x"))

        with pytest.raises(NotItsTurn):
            imports.apply_chunk(many.job_id)

        assert pauses.FAILURES <= self.asked_of_shop(sites)
        assert self.asked_of_shop(sites) <= pauses.FAILURES + 1

    def test_dead_links_are_answers(self, many, sites, answers):
        answers(FetchStatusError(404, "x"))

        apply_the_rest(many)

        assert self.asked_of_shop(sites) == 20

    def test_after_the_last_pause_it_is_given_up(
        self, many, sites, answers, monkeypatch
    ):
        monkeypatch.setattr(pauses, "PAUSES", (timedelta(0),) * 4)
        answers(FetchBusyError("x"))

        apply_the_rest(many)

        assert became(many) == [("FAILED", SILENT)] * 20 + [("ADDED", "")]
        assert self.asked_of_shop(sites) <= 10
        many.refresh_from_db()
        assert (
            many.job.pk
            and CatalogueJob.objects.get(pk=many.job_id).status == "DONE"
        )

    def test_one_that_answers_again_gets_them_all(
        self, many, sites, monkeypatch
    ):
        """It gives four pictures, then asks for a pause, again and again."""
        monkeypatch.setattr(pauses, "PAUSES", (timedelta(0),) * 4)
        given = [0]

        def limited():
            given[0] += 1
            return (
                FetchBusyError("x")
                if given[0] % 5 == 0
                else picture(size=10 + given[0])
            )

        for number in range(20):
            sites.there[f"https://shop.example.com/{number}.png"] = limited

        apply_the_rest(many)

        assert set(became(many)) == {("ADDED", "")}

    @pytest.mark.parametrize("dead", [1, 2, 3])
    def test_pictures_it_is_always_busy_for_fail_alone(
        self, many, sites, monkeypatch, dead
    ):
        """A shop that says 503 for a picture it cannot make smaller. They
        are the first of the file."""
        monkeypatch.setattr(pauses, "PAUSES", (timedelta(0),) * 4)
        for number in range(20):
            sites.there[f"https://shop.example.com/{number}.png"] = (
                FetchBusyError("x")
                if number < dead
                else picture(size=10 + number)
            )

        apply_the_rest(many)

        assert became(many) == [
            *[("FAILED", SILENT)] * dead,
            *[("ADDED", "")] * (21 - dead),
        ]
        first = "https://shop.example.com/0.png"
        assert sites.asked.count(first) == fetching.MAX_BUSY

    def test_a_person_can_have_it_asked_again(
        self, many, sites, answers, monkeypatch
    ):
        monkeypatch.setattr(pauses, "PAUSES", (timedelta(0),) * 4)
        answers(FetchBusyError("x"))
        apply_the_rest(many)
        for number in range(20):
            sites.there[f"https://shop.example.com/{number}.png"] = picture(
                size=10 + number
            )

        imports.go_on_with_pictures(many.job_id)
        apply_the_rest(many)

        assert set(became(many)) == {("ADDED", "")}

    def test_trying_again_reaches_a_good_picture_behind_many_busy_ones(
        self, owner, sites
    ):
        """With 12 always-busy pictures in a row, the first round gives the
        site up before reaching the good one; trying again keeps the busy ones
        behind the unasked ones so the good picture is fetched."""
        rows = []
        for number in range(13):
            plain_product(f"b{number}")
            address = f"https://shop.example.com/{number}.png"
            rows.append([f"b{number}", address])
            sites.there[address] = (
                FetchBusyError("x") if number < 12 else picture(size=22)
            )
        this = begun(owner, csv_file(["sku", "images"], *rows))
        good = "https://shop.example.com/12.png"

        clock = [timezone.now()]

        def run_with_pauses() -> None:
            more = True
            while more:
                try:
                    more = imports.apply_chunk(this.job_id)
                except NotItsTurn as later:
                    clock[0] += later.again_after + timedelta(seconds=1)

        with mock.patch.object(pauses.timezone, "now", lambda: clock[0]):
            run_with_pauses()
            assert became(this) == [("FAILED", SILENT)] * 13
            assert good not in sites.asked

            imports.go_on_with_pictures(this.job_id)
            run_with_pauses()

        assert became(this) == [("FAILED", SILENT)] * 12 + [("ADDED", "")]
        assert good in sites.asked

    def test_trying_again_gives_previously_busy_pictures_a_full_round(
        self, owner, sites, monkeypatch
    ):
        """Once every remaining picture of a site was busy in an earlier
        round, trying again shifts their busy counts down so a single busy
        answer in the new round does not fail one immediately."""
        monkeypatch.setattr(pauses, "PAUSES", (timedelta(0),) * 4)
        plain_product("solo")
        address = "https://shop.example.com/solo.png"
        sites.there[address] = FetchBusyError("x")
        this = begun(owner, csv_file(["sku", "images"], ["solo", address]))
        apply_the_rest(this)
        assert became(this) == [("FAILED", SILENT)]

        attempts = iter([FetchBusyError("x"), picture(size=20)])
        sites.there[address] = lambda: next(attempts)
        imports.go_on_with_pictures(this.job_id)
        apply_the_rest(this)

        assert became(this) == [("ADDED", "")]

    def test_trying_again_is_a_round_beside_a_picture_that_was_never_busy(
        self, owner, sites, monkeypatch
    ):
        """A picture that is gone never says busy, so nothing is taken off
        for its site: the busy one still gets more than its first answer."""
        monkeypatch.setattr(pauses, "PAUSES", (timedelta(0),) * 4)
        plain_product("solo")
        gone = "https://shop.example.com/gone.png"
        address = "https://shop.example.com/solo.png"
        sites.there[address] = FetchBusyError("x")
        this = begun(
            owner,
            csv_file(["sku", "images"], ["solo", f"{gone} | {address}"]),
        )
        apply_the_rest(this)
        assert [state for state, _why in became(this)] == ["FAILED", "FAILED"]

        attempts = iter([FetchBusyError("x"), picture(size=20)])
        sites.there[address] = lambda: next(attempts)
        imports.go_on_with_pictures(this.job_id)
        apply_the_rest(this)

        assert [state for state, _why in became(this)] == ["FAILED", "ADDED"]


def _volume(free: int):
    return mock.patch.object(
        disk.shutil,
        "disk_usage",
        return_value=SimpleNamespace(total=100, used=100 - free, free=free),
    )


class TestTheRoomOnTheVolume:
    WHY = (
        "There is no room for more pictures now. Try the missing pictures "
        "again later."
    )

    def test_a_volume_that_is_nearly_full_takes_none(
        self, owner, cup, sites, caplog
    ):
        old = image(cup, is_main=True)
        with _volume(free=14), caplog.at_level(logging.ERROR):
            this = apply_all(
                uploaded(owner, file_of(f"{A} | {B}"), replace_pictures=True),
                owner,
            )

        assert became(this) == [("FAILED", self.WHY)] * 2
        assert sites.asked == []
        assert of(cup) == [(old.image.name, True)]
        assert this.job.status == "DONE"
        assert "stores no more pictures" in caplog.text

        with _volume(free=15):
            imports.go_on_with_pictures(this.job_id)
            apply_the_rest(this)
        assert of(cup) == [(A, True), (B, False)]

    def test_a_file_the_store_has_takes_none(self, owner, cup, sites):
        own = image(plain_product("other"))

        with _volume(free=1):
            this = apply_all(
                uploaded(owner, file_of(f"{A} | {own.image.url}")), owner
            )

        assert became(this) == [("FAILED", self.WHY), ("ADDED", "")]
        assert of(cup) == [(own.image.name, True)]

    def test_it_is_asked_before_each_picture(self, owner, cup, sites):
        room = iter([True, True, False])

        with mock.patch.object(
            fetching, "_has_space", side_effect=lambda: next(room, False)
        ):
            this = apply_all(uploaded(owner, file_of(f"{A} | {B}")), owner)

        assert became(this) == [("ADDED", ""), ("FAILED", self.WHY)]


class TestWhatALogHolds:
    def test_no_part_of_an_address_that_cannot_be_a_file_name(
        self, owner, cup, sites, caplog
    ):
        address = "https://img.example.com/hunter2key%5c..%5cx.png"
        sites.there[address] = picture()

        with caplog.at_level(logging.DEBUG):
            this = apply_all(uploaded(owner, file_of(address)), owner)

        assert became(this) == [("ADDED", "")]
        assert of(cup) == [(address, True)]
        assert "hunter2" not in caplog.text

    def test_where_it_went_wrong_and_not_what_was_said(
        self, owner, cup, sites, caplog, monkeypatch
    ):
        def fails(*_args):
            raise RuntimeError(f"{A}?token=hunter2")

        monkeypatch.setattr(fetching, "_store", fails)
        with caplog.at_level(logging.DEBUG):
            this = apply_all(uploaded(owner, file_of(A)), owner)

        assert became(this) == [
            ("FAILED", "Something went wrong with this picture.")
        ]
        assert "hunter2" not in caplog.text
        assert "RuntimeError at " in caplog.text
        assert __file__ in caplog.text


@pytest.mark.parametrize("kind", ["JPEG", "AVIF"])
def test_a_picture_cut_off_on_its_way_is_none(
    owner, cup, sites, settings, kind, caplog
):
    settings.UPLOAD_IMAGE_MAX_PIXELS = 1_000
    whole = picture(size=600, kind=kind)
    sites.there[A] = whole[: len(whole) * 2 // 3]

    with caplog.at_level(logging.ERROR):
        this = apply_all(uploaded(owner, file_of(A)), owner)

    assert became(this) == [("FAILED", "There is no picture at this address.")]
    assert caplog.text == ""


def test_a_picture_cut_off_after_making_a_pdf_is_none(
    owner, cup, sites, settings, caplog
):
    """Making a PDF via WeasyPrint must not leave Pillow accepting truncated
    images for the rest of the process."""
    pdf = confirmation_documents._pdf(
        "legal/withdrawal_form.html",
        {
            "form": MODEL_WITHDRAWAL_FORMS["en"],
            "language": "en",
            "seller_lines": ["Shop"],
            "sent_with": "Order #1",
        },
    )
    assert pdf.startswith(b"%PDF")
    assert ImageFile.LOAD_TRUNCATED_IMAGES is False

    settings.UPLOAD_IMAGE_MAX_PIXELS = 1_000
    whole = picture(size=600, kind="JPEG")
    sites.there[A] = whole[: len(whole) * 2 // 3]

    caplog.clear()
    with caplog.at_level(logging.ERROR):
        this = apply_all(uploaded(owner, file_of(A)), owner)

    assert became(this) == [("FAILED", "There is no picture at this address.")]
    assert caplog.text == ""


def test_a_site_rests_until_its_pause_is_over(owner, cup, sites):
    this = begun(owner, file_of(A))
    later = timezone.now() + timedelta(minutes=2)
    CatalogueImport.objects.filter(pk=this.pk).update(
        sites={
            "img.example.com": {
                "failed": 0,
                "pauses": 1,
                "until": later.isoformat(),
            }
        }
    )

    with pytest.raises(NotItsTurn):
        imports.apply_chunk(this.job_id)
    assert sites.asked == []

    with mock.patch.object(
        pauses.timezone, "now", return_value=later + timedelta(seconds=1)
    ):
        apply_the_rest(this)
    assert of(cup) == [(A, True)]


@pytest.mark.django_db(transaction=True)
def test_a_try_that_was_stopped_is_none_of_the_next_round(owner, cup, sites):
    """What it had fetched comes after a person asked for the pictures again:
    they can once it is over."""
    this = begun(owner, file_of(A))
    imports.stop(this.job_id)

    with (
        lock_held_elsewhere(
            f"catalogue-apply:{connection.schema_name}:{this.job_id}"
        ),
        pytest.raises(NotNow, match="still ending"),
    ):
        imports.go_on_with_pictures(this.job_id)

    imports.go_on_with_pictures(this.job_id)
    apply_the_rest(this)
    assert of(cup) == [(A, True)]


def test_stopped_before_they_are_in_their_places(
    owner, cup, sites, monkeypatch
):
    """Every picture is there, and what the row wanted of them is not done."""
    old = image(cup, is_main=True)
    this = begun(owner, file_of(A), replace_pictures=True)
    real = fetching._store

    def stopped_after_it(*args):
        done = real(*args)
        imports.stop(this.job_id)
        return done

    monkeypatch.setattr(fetching, "_store", stopped_after_it)
    apply_the_rest(this)
    assert (old.image.name, True) in of(cup)
    monkeypatch.setattr(fetching, "_store", real)

    imports.go_on_with_pictures(this.job_id)
    apply_the_rest(this)

    assert of(cup) == [(A, True)]
    assert sites.asked == [A]


def test_an_undo_shown_before_is_not_the_one_after_a_new_picture(
    owner, cup, sites
):
    there = sites.there.pop(A)
    this = apply_all(uploaded(owner, file_of(A, mpn="M")), owner)
    undo = undo_of(this, owner)
    sites.there[A] = there

    imports.go_on_with_pictures(this.job_id)
    apply_the_rest(this)

    with pytest.raises(NotNow, match="not waiting to be applied"):
        imports.start_applying(
            undo.job_id, owner, skip_errors=False, may_set_cost=False
        )
    assert of(cup) == [(A, True)]
    undone(this, owner)
    assert of(cup) == []


def test_the_counts_cost_the_same_for_more_pictures(owner, cup, sites):
    this = apply_all(uploaded(owner, file_of(f"{A} | {B}")), owner)

    with CaptureQueriesContext(connection) as queries:
        fetching.count(this)

    assert "GROUP BY" in queries[0]["sql"]
    assert (this.pictures_added, this.pictures_failed) == (2, 0)
