"""The pictures of an import: what a file says of them, and how they are
fetched and put in their places (cases P of django#1252)."""

from __future__ import annotations

import logging
from datetime import timedelta
from unittest import mock

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.utils import timezone

from core.net.safe_fetch import (
    FetchTemporaryError,
    FetchTimeoutError,
    ResponseTooLargeError,
    UnsafeUrlError,
)
from product.catalogue import fetching, imports
from product.catalogue.imports import NotItsTurn, NotNow
from product.models import (
    CatalogueImport,
    CatalogueImportPicture,
    CatalogueJob,
    Product,
    ProductImage,
)
from product.tasks import apply_catalogue_import
from tests.integration.product.catalogue.files import cells_of, export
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
    STORE,
    states,
)
from tests.integration.product.catalogue.test_import_apply import (
    product as plain_product,
)
from tests.integration.product.catalogue.uploads import (
    apply_all,
    apply_the_rest,
    csv_file,
    problems,
    rows_of,
    told,
    uploaded,
)
from tests.utils.concurrency import lock_held_elsewhere
from vat.models import Vat

NO_TEXT = (
    "2 new pictures have no text (image_alt). It is what a screen reader reads."
)


def became(this: CatalogueImport) -> list[tuple[str, str]]:
    return list(this.pictures.order_by("pk").values_list("state", "why"))


pytestmark = pytest.mark.usefixtures("media")


class TestWhatTheCheckSays:
    def test_nothing_is_asked_for_before_apply(self, owner, cup, sites):
        this = uploaded(owner, file_of(f"{A} | {B}"))

        [row] = rows_of(this)
        assert sites.asked == []
        assert (row.action, this.to_update, this.pictures_total) == (
            "UPDATE",
            1,
            2,
        )
        assert row.changes == {"images": [None, f"{A} | {B}"]}
        assert this.notices == [
            {
                "text": "Pictures are fetched from: img.example.com (2).",
                "serious": False,
            }
        ]
        assert told(row) == [
            (
                "images",
                NO_TEXT,
            )
        ]

    def test_our_own_file_changes_nothing(self, owner, cup, sites):
        image(cup, "black", is_main=True)
        image(cup, "white")
        [cells] = cells_of(export(owner, [cup]))
        assert cells["images"].count("|") == 1

        this = uploaded(owner, file_of(cells["images"]))

        assert (rows_of(this)[0].action, this.pictures_total) == (
            "UNCHANGED",
            0,
        )
        assert CatalogueImportPicture.objects.count() == 0

    @pytest.mark.parametrize(
        ("cells", "column"),
        [
            ({"images": "#CLEAR"}, "images"),
            ({"images": f"{A} | {A}"}, "images"),
            ({"images": f"{A} | | {B}"}, "images"),
            ({"images": A, "image_alt_el": "α | β"}, "image_alt_el"),
            ({"image_alt_el": "α"}, "image_alt_el"),
            ({"images": A, "image_alt_el": "α" * 256}, "image_alt_el"),
            (
                {"images": " | ".join(f"{A}?{n}" for n in range(11))},
                "images",
            ),
        ],
    )
    def test_what_is_an_error(self, owner, cup, cells, column):
        this = uploaded(
            owner, csv_file(["sku", *cells], ["cup", *cells.values()])
        )

        assert problems(rows_of(this)[0]) == [(column, "error")]
        assert this.pictures_total == 0

    @pytest.mark.parametrize(
        ("address", "why"),
        [
            ("photo.jpg", "This is not a web address."),
            ("ftp://example.com/a.png", "This address cannot be opened."),
            ("http://u:p@example.com/a.png", "This address cannot be opened."),
            ("http://example.com:8080/a.png", "This address cannot be opened."),
        ],
    )
    def test_an_address_that_can_never_be_opened(
        self, owner, cup, sites, address, why
    ):
        """The rest of the row goes on."""
        this = uploaded(owner, file_of(f"{address} | {A}", mpn="M"))
        assert ("images", f"Picture 1: {why}") in told(rows_of(this)[0])

        this = apply_all(this, owner)

        assert became(this) == [("FAILED", why), ("ADDED", "")]
        assert sites.asked == [A]
        assert of(cup) == [(A, True)]
        cup.refresh_from_db()
        assert cup.mpn == "M"

    def test_too_many_for_one_file(self, owner, cup, settings):
        settings.CATALOGUE_IMPORT_MAX_PICTURES = 1
        this = imports.request_import(
            owner,
            ContentFile(file_of(f"{A} | {B}")),
            may_set_cost=False,
            language="en",
            publish_new=False,
            create_names=False,
            create_structure=False,
            replace_pictures=False,
            refetch_pictures=False,
        )
        imports.check(this.pk)

        this.refresh_from_db()
        assert (this.status, this.error_code) == ("FAILED", "REFUSED")


class TestHowTheyAreAdded:
    def test_a_new_product_gets_them_in_order(self, owner, sites):
        Vat.objects.get_or_create(value=24)
        head = ["sku", "name_el", "price", "vat", "images", "image_alt_el"]
        this = apply_all(
            uploaded(
                owner,
                csv_file(head, ["new", "Νέο", 10, 24, f"{A} | {B}", "α | β"]),
            ),
            owner,
        )

        new = Product.objects.get(sku="new")
        assert of(new) == [(A, True), (B, False)]
        assert [
            each.translations.get(language_code="el").alt_text
            for each in new.images.order_by("sort_order")
        ] == ["α", "β"]
        first = new.images.get(is_main=True)
        assert first.image.name.startswith("uploads/products/a-")
        assert first.image.name.endswith(".png")
        assert (first.image_width, first.image_height) == (40, 40)
        assert len(first.source_sha256) == 64
        assert (this.job.status, this.pictures_added, this.pictures_failed) == (
            "DONE",
            2,
            0,
        )

    def test_they_join_those_that_are_there(self, owner, cup, sites):
        old = image(cup, is_main=True)

        apply_all(uploaded(owner, file_of(f"{old.image.url} | {A}")), owner)

        assert of(cup) == [(old.image.name, True), (A, False)]
        assert sites.asked == [A]

    def test_the_first_of_the_cell_becomes_the_main_one(
        self, owner, cup, sites
    ):
        old = image(cup, is_main=True)

        apply_all(uploaded(owner, file_of(A)), owner)

        assert of(cup) == [(A, True), (old.image.name, False)]

    @pytest.mark.parametrize("had_one", [True, False])
    def test_when_the_first_fails(self, owner, cup, sites, had_one):
        """The main one stays, or else the first that came is it."""
        if had_one:
            old = image(cup, is_main=True)
        del sites.there[A]

        this = apply_all(uploaded(owner, file_of(f"{A} | {B}")), owner)

        assert became(this) == [
            ("FAILED", "The address answered 404."),
            ("ADDED", ""),
        ]
        assert of(cup) == (
            [(old.image.name, True), (B, False)] if had_one else [(B, True)]
        )

    def test_a_file_of_this_store_is_shared_and_not_fetched(
        self, owner, cup, sites
    ):
        theirs = image(plain_product("other"), is_main=True)

        this = apply_all(uploaded(owner, file_of(theirs.image.url)), owner)

        assert (sites.asked, became(this)) == ([], [("ADDED", "")])
        assert of(cup) == [(theirs.image.name, True)]
        assert this.notices == []

    def test_a_file_of_another_store_is_an_outside_address(
        self, owner, cup, sites
    ):
        address = "https://static.example.com/media/another_store/uploads/products/x.png"
        sites.there[address] = picture("red")

        apply_all(uploaded(owner, file_of(address)), owner)

        assert sites.asked == [address]

    def test_the_same_address_again_is_not_fetched(self, owner, cup, sites):
        apply_all(uploaded(owner, file_of(A)), owner)

        again = uploaded(owner, file_of(A))

        assert (rows_of(again)[0].action, again.pictures_total) == (
            "UNCHANGED",
            0,
        )

    def test_the_same_bytes_are_kept_once(self, owner, cup, sites):
        sites.there[B] = sites.there[A]

        this = apply_all(uploaded(owner, file_of(f"{A} | {B}")), owner)

        assert became(this) == [("ADDED", ""), ("THERE", "")]
        assert of(cup) == [(A, True)]

    @pytest.mark.parametrize("changed", [True, False])
    def test_fetched_again(self, owner, cup, sites, changed):
        """One that changed at its source takes the place of the old one, in a
        file of its own: its address is new to every cache."""
        apply_all(uploaded(owner, file_of(f"{A} | {B}")), owner)
        old = cup.images.get(source_url=A)
        if changed:
            sites.there[A] = picture("yellow")

        this = apply_all(
            uploaded(owner, file_of(f"{A} | {B}"), refetch_pictures=True),
            owner,
        )

        assert became(this) == [
            ("ADDED" if changed else "THERE", ""),
            ("THERE", ""),
        ]
        assert of(cup) == [(A, True), (B, False)]
        now = cup.images.get(source_url=A)
        assert (now.image.name != old.image.name) is changed
        assert default_storage.exists(old.image.name)

    def test_the_text_of_one_that_is_there(self, owner, cup, sites):
        old = image(cup, is_main=True)
        old.set_current_language("el")
        old.alt_text = "παλιό"
        old.save()

        this = uploaded(owner, file_of(old.image.url, image_alt_el="νέο"))
        assert rows_of(this)[0].changes == {"image_alt_el": ["παλιό", "νέο"]}
        this = apply_all(this, owner)

        assert old.translations.get(language_code="el").alt_text == "νέο"
        assert (sites.asked, rows_of(this)[0].wrote) == ([], ["image_alt_el"])


class TestReplace:
    def test_the_old_ones_go_once_all_new_ones_are_there(
        self, owner, cup, sites
    ):
        first, second = image(cup, is_main=True), image(cup, "white")

        apply_all(
            uploaded(
                owner,
                file_of(f"{B} | {second.image.url} | {A}"),
                replace_pictures=True,
            ),
            owner,
        )

        assert of(cup) == [(B, True), (second.image.name, False), (A, False)]
        assert default_storage.exists(first.image.name)

    @pytest.mark.parametrize("failing", [[A], [A, B]])
    def test_one_that_fails_keeps_the_old_ones(
        self, owner, cup, sites, failing
    ):
        old = image(cup, is_main=True)
        for address in failing:
            del sites.there[address]

        apply_all(
            uploaded(owner, file_of(f"{A} | {B}"), replace_pictures=True),
            owner,
        )

        assert (old.image.name, True) in of(cup)
        assert len(of(cup)) == 3 - len(failing)

    def test_the_failed_one_tried_again_completes_it(self, owner, cup, sites):
        image(cup, is_main=True)
        there = sites.there.pop(A)
        this = apply_all(
            uploaded(owner, file_of(f"{A} | {B}"), replace_pictures=True),
            owner,
        )
        sites.there[A] = there

        imports.go_on_with_pictures(this.job_id)
        apply_the_rest(this)

        assert of(cup) == [(A, True), (B, False)]


class TestOneThatFails:
    @pytest.mark.parametrize(
        ("found", "why"),
        [
            (b"<html>not here</html>", "There is no picture at this address."),
            (
                b"<svg xmlns='http://www.w3.org/2000/svg'/>",
                "There is no picture at this address.",
            ),
            (
                ResponseTooLargeError("x"),
                "The file is larger than 10 MB.",
            ),
            (
                UnsafeUrlError("db.internal resolves to 10.0.0.5"),
                "This address cannot be opened.",
            ),
            (RuntimeError("secret"), "Something went wrong with this picture."),
        ],
    )
    def test_says_why_in_plain_words(
        self, owner, cup, sites, found, why, caplog
    ):
        address = f"{A}?token=hunter2"
        sites.there[address] = found

        with caplog.at_level(logging.DEBUG):
            this = apply_all(
                uploaded(owner, file_of(f"{address} | {B}")), owner
            )

        assert became(this) == [("FAILED", why), ("ADDED", "")]
        assert (this.job.status, states(this)) == ("DONE", ["APPLIED"])
        assert "hunter2" not in caplog.text
        assert "10.0.0.5" not in caplog.text

    @pytest.mark.parametrize("kind", ["GIF", "BMP"])
    def test_a_kind_that_a_product_does_not_show(self, owner, cup, sites, kind):
        sites.there[A] = picture(kind=kind)

        this = apply_all(uploaded(owner, file_of(A)), owner)

        [(state, why)] = became(this)
        assert state == "FAILED"
        assert why.endswith("images can be uploaded.")

    @pytest.mark.parametrize(
        ("error", "why"),
        [
            (
                FetchTemporaryError("x"),
                "The address did not answer. Try again later.",
            ),
            (
                FetchTimeoutError("x"),
                "The address took too long to answer.",
            ),
        ],
    )
    def test_what_may_pass_is_tried_once_more_after_the_others(
        self, owner, cup, sites, settings, error, why
    ):
        settings.CATALOGUE_IMPORT_PICTURES_AT_ONCE = 1
        sites.there[A] = error

        this = apply_all(uploaded(owner, file_of(f"{A} | {B}")), owner)

        assert sites.asked == [A, B, A]
        assert became(this) == [("FAILED", why), ("ADDED", "")]

    @pytest.mark.parametrize(
        "address",
        [
            "http://127.0.0.1/a.png",
            "http://169.254.169.254/latest/meta-data",
            "http://10.0.0.5/a.png",
            "http://[::1]/a.png",
            "http://2130706433/a.png",
            "http://localhost/a.png",
        ],
    )
    def test_an_address_of_the_inside_is_never_opened(
        self, owner, cup, address
    ):
        """With the real ``safe_fetch``."""
        with mock.patch("urllib3.util.connection.create_connection") as connect:
            this = apply_all(uploaded(owner, file_of(address)), owner)

        [(state, why)] = became(this)
        assert state == "FAILED"
        assert why in (
            "This address cannot be opened.",
            "This is not a web address.",
        )
        assert connect.call_count == 0

    def test_too_much_for_one_import(self, owner, cup, sites, settings):
        size = len(sites.there[A])
        settings.CATALOGUE_IMPORT_PICTURES_AT_ONCE = 1
        settings.CATALOGUE_IMPORT_MAX_PICTURES_BYTES = size + 5

        this = apply_all(uploaded(owner, file_of(f"{A} | {B}")), owner)

        assert [state for state, _why in became(this)] == ["ADDED", "FAILED"]
        # The second came too, and there was no room for it.
        assert this.pictures_bytes == size + len(sites.there[B])

    def test_the_pictures_of_a_row_that_failed(self, owner, cup, sites):
        this = uploaded(owner, file_of(A, mpn="M"))
        with mock.patch.object(imports, "save_changes", side_effect=IndexError):
            this = apply_all(this, owner)

        assert became(this) == [("FAILED", "Its row could not be applied.")]
        assert (sites.asked, this.job.status) == ([], "DONE")
        assert this.can_go_on_with_pictures is False

    def test_a_product_deleted_after_its_row(self, owner, cup, sites):
        this = uploaded(owner, file_of(A))
        sites.there[A] = lambda: (
            Product.objects.filter(pk=cup.pk),
            picture("red"),
        )[1]
        imports.start_applying(
            this.job_id, owner, skip_errors=False, may_set_cost=False
        )
        assert imports.apply_chunk(this.job_id) is True
        cup.delete()

        apply_the_rest(this)

        assert became(this) == [("FAILED", "The product was deleted.")]
        assert ProductImage.objects.count() == 0


class TestHowTheyAreFetched:
    def test_few_at_once_and_fewer_from_one_site(self, owner, sites):
        sites.seconds = 0.05
        rows = []
        for number in range(6):
            plain_product(f"p{number}")
            addresses = [
                f"https://slow.example.com/{number}.png",
                f"https://slow.example.com/{number}-side.png",
                f"https://s{number}.example.org/{number}.png",
            ]
            for place, address in enumerate(addresses):
                sites.there[address] = picture(size=10 + number * 3 + place)
            rows.append([f"p{number}", " | ".join(addresses)])

        this = apply_all(
            uploaded(owner, csv_file(["sku", "images"], *rows)), owner
        )

        assert this.pictures_added == 18
        assert (sites.most, sites.most_of_site) == (4, 2)

    @pytest.fixture
    def begun(self, owner, cup, sites, settings) -> CatalogueImport:
        """The rows are applied, and the pictures are next, one at a time."""
        settings.CATALOGUE_IMPORT_PICTURES_AT_ONCE = 1
        this = uploaded(owner, file_of(f"{A} | {B} | {C}"))
        imports.start_applying(
            this.job_id, owner, skip_errors=False, may_set_cost=False
        )
        assert imports.apply_chunk(this.job_id) is True
        assert (states(this), sites.asked) == (["APPLIED"], [])
        return this

    def test_a_store_leaves_the_turn_after_a_while(
        self, begun, cup, monkeypatch
    ):
        monkeypatch.setattr(fetching, "CHUNK_SECONDS", 0)
        with pytest.raises(NotItsTurn) as later:
            imports.apply_chunk(begun.job_id)
        assert later.value.again_after == fetching.PAUSE
        # One that waits asks at least once in every pause.
        assert fetching.TURN_AGAIN_AFTER < fetching.PAUSE

    def test_the_task_comes_back(self, begun, monkeypatch):
        monkeypatch.setattr(fetching, "CHUNK_SECONDS", 0)
        with mock.patch("product.tasks.dispatch_on_commit") as dispatch:
            apply_catalogue_import.apply(
                args=[begun.job_id], headers=STORE, throw=True
            )
        [call] = dispatch.call_args_list
        assert call.args == (apply_catalogue_import, [begun.job_id])
        assert call.kwargs == {"countdown": 6.0}

    def test_killed_in_the_middle_each_comes_once(
        self, begun, cup, sites, monkeypatch
    ):
        real, calls = fetching._store, []

        def die_after_the_first(*args):
            calls.append(1)
            if len(calls) == 2:
                raise SystemExit
            return real(*args)

        monkeypatch.setattr(fetching, "_store", die_after_the_first)
        with pytest.raises(SystemExit):
            imports.apply_chunk(begun.job_id)
        assert [state for state, _why in became(begun)] == [
            "ADDED",
            "WAITING",
            "WAITING",
        ]

        apply_the_rest(begun)

        assert of(cup) == [(A, True), (B, False), (C, False)]
        # The one whose work died comes after the others, and in its place.
        assert sites.asked == [A, B, C, B]

    def test_stop_and_go_on(self, begun, cup, owner, sites, monkeypatch):
        real = fetching._store

        def stopped_after_the_first(*args):
            done = real(*args)
            imports.stop(begun.job_id)
            return done

        monkeypatch.setattr(fetching, "_store", stopped_after_the_first)
        assert imports.apply_chunk(begun.job_id) is False
        begun.refresh_from_db()
        begun.job.refresh_from_db()
        assert (begun.job.status, begun.is_busy) == ("STOPPED", False)
        assert [url for url, _main in of(cup)] == [A]
        monkeypatch.setattr(fetching, "_store", real)

        imports.go_on_with_pictures(begun.job_id)
        apply_the_rest(begun)

        begun.job.refresh_from_db()
        assert begun.job.status == "DONE"
        assert of(cup) == [(A, True), (B, False), (C, False)]
        assert sites.asked.count(A) == 1
        with pytest.raises(NotNow, match="no pictures to try again"):
            imports.go_on_with_pictures(begun.job_id)

    def test_stopped_during_a_download(self, begun, cup, sites, monkeypatch):
        """What was on its way when someone pressed Stop is not stored."""
        real = fetching._found

        def stopped_meanwhile(*args):
            found = real(*args)
            imports.stop(begun.job_id)
            return found

        monkeypatch.setattr(fetching, "_found", stopped_meanwhile)

        assert imports.apply_chunk(begun.job_id) is False

        begun.job.refresh_from_db()
        assert begun.job.status == "STOPPED"
        assert (sites.asked, of(cup)) == ([A], [])
        assert begun.pictures.filter(state="WAITING").count() == 3

    def test_it_never_counts_as_stalled_while_it_waits(self, begun):
        CatalogueImport.objects.update(resumed=imports.MAX_RESUMES)
        CatalogueJob.objects.update(
            updated_at=timezone.now() - imports.STALLED_AFTER - timedelta(1)
        )
        with (
            mock.patch.object(fetching, "go_on", side_effect=AssertionError),
            mock.patch.object(
                imports, "held_if_free", side_effect=imports.LockTaken
            ),
            pytest.raises(NotItsTurn),
        ):
            imports.apply_chunk(begun.job_id)

        assert imports.stalled() == []


@pytest.mark.django_db(transaction=True)
def test_one_store_fetches_at_a_time(owner, sites):
    plain_product("cup")
    this = uploaded(owner, file_of(A))
    imports.start_applying(
        this.job_id, owner, skip_errors=False, may_set_cost=False
    )
    imports.apply_chunk(this.job_id)

    with (
        lock_held_elsewhere(fetching.TURN),
        pytest.raises(NotItsTurn) as later,
    ):
        imports.apply_chunk(this.job_id)

    assert later.value.again_after == fetching.TURN_AGAIN_AFTER
    assert sites.asked == []
    assert imports.apply_chunk(this.job_id) is False
    assert sites.asked == [A]
