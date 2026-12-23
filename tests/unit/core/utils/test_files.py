import unittest

from core.utils.files import (
    MAX_FILENAME_LENGTH,
    MAX_STORED_NAME_LENGTH,
    readable_file_name,
    sanitize_filename,
    unique_upload_name,
)

_RANDOM_STEM = r"[0-9a-f]{12}"


class TestSanitizeFilename(unittest.TestCase):
    def test_safe_names_are_unchanged(self):
        for name in (
            "document.txt",
            "My-File_Name.123.txt",
            "IMG_20231225_143052.jpg",
            "archive.tar.gz",
            "MyFile.TXT",
            "filename",
        ):
            with self.subTest(name=name):
                self.assertEqual(sanitize_filename(name), name)

    def test_unsafe_characters_are_removed(self):
        cases = [
            ("my document.txt", "mydocument.txt"),
            ("My Document (1).pdf", "MyDocument1.pdf"),
            ("file!!!???###.txt", "file.txt"),
            ("file\x00name.txt", "filename.txt"),
            ("file<script>.txt", "filescript.txt"),
            ("x.p!n@g", "x.png"),
        ]
        for given, expected in cases:
            with self.subTest(given=given):
                self.assertEqual(sanitize_filename(given), expected)

    def test_greek_is_transliterated_and_keeps_its_extension(self):
        """The regression: ``εικόνα.png`` used to be stored as ``png``."""
        self.assertEqual(sanitize_filename("εικόνα.png"), "eikona.png")

    def test_accents_are_folded(self):
        self.assertEqual(sanitize_filename("résumé.pdf"), "resume.pdf")

    def test_untransliterable_stem_gets_a_random_one(self):
        for name in ("файл.txt", "文件.txt", "😀.txt"):
            with self.subTest(name=name):
                self.assertRegex(
                    sanitize_filename(name), rf"^{_RANDOM_STEM}\.txt$"
                )

    def test_name_is_never_empty(self):
        for name in ("", ".", ".....", "@#$%", "   \t  "):
            with self.subTest(name=name):
                self.assertRegex(sanitize_filename(name), rf"^{_RANDOM_STEM}$")

    def test_directory_components_are_dropped(self):
        cases = [
            ("../../../etc/passwd", "passwd"),
            ("path/to/file.txt", "file.txt"),
            ("..\\..\\windows\\image.png", "image.png"),
        ]
        for given, expected in cases:
            with self.subTest(given=given):
                self.assertEqual(sanitize_filename(given), expected)

    def test_dots_are_collapsed_and_trimmed(self):
        cases = [
            ("file...name....txt", "file.name.txt"),
            ("...filename.txt", "filename.txt"),
        ]
        for given, expected in cases:
            with self.subTest(given=given):
                self.assertEqual(sanitize_filename(given), expected)

    def test_truncation_keeps_the_extension(self):
        result = sanitize_filename("a" * 60 + ".jpeg")
        self.assertEqual(len(result), MAX_FILENAME_LENGTH)
        self.assertTrue(result.endswith(".jpeg"))

    def test_idempotent(self):
        once = sanitize_filename("Στιγμιότυπο οθόνης.PNG")
        self.assertEqual(sanitize_filename(once), once)

    def test_non_string_input_raises(self):
        for value in (None, 123, ["file.txt"]):
            with self.subTest(value=value):
                with self.assertRaises((TypeError, AttributeError)):
                    sanitize_filename(value)


class TestUniqueUploadName(unittest.TestCase):
    def test_it_keeps_the_readable_part_and_the_extension(self):
        cases = [
            ("red shoes.PNG", r"red shoes-[0-9a-f]{32}\.PNG"),
            ("κόκκινα.jpg", r"κόκκινα-[0-9a-f]{32}\.jpg"),
            ("v1.2.webp", r"v1\.2-[0-9a-f]{32}\.webp"),
            ("blob", r"blob-[0-9a-f]{32}"),
        ]
        for given, expected in cases:
            with self.subTest(given=given):
                self.assertRegex(
                    unique_upload_name("uploads/x", given),
                    rf"^uploads/x/{expected}$",
                )

    def test_a_copy_of_a_stored_file_gets_one_random_part(self):
        stored = unique_upload_name("uploads/x", "shoes.png")

        copy = unique_upload_name("uploads/y", stored)

        self.assertRegex(copy, r"^uploads/y/shoes-[0-9a-f]{32}\.png$")
        self.assertNotEqual(copy[-36:], stored[-36:])

    def test_a_person_reads_the_name_without_the_random_part(self):
        cases = [
            (unique_upload_name("uploads/x", "κόκκινα.jpg"), "κόκκινα.jpg"),
            (unique_upload_name("uploads/x", "blob"), "blob"),
            ("uploads/builder/hero.jpg", "hero.jpg"),
            (
                "uploads/x/order-0123456789abcdef.png",
                "order-0123456789abcdef.png",
            ),
        ]
        for stored, read in cases:
            with self.subTest(stored=stored):
                self.assertEqual(readable_file_name(stored), read)

    def test_what_is_too_long_for_an_extension_is_none(self):
        name = unique_upload_name("uploads/products", "a." + "b" * 80)

        self.assertRegex(name, r"^uploads/products/a-[0-9a-f]{32}$")

    def test_the_same_file_name_never_comes_back(self):
        names = {unique_upload_name("uploads/x", "a.png") for _ in range(50)}
        self.assertEqual(len(names), 50)

    def test_a_long_name_loses_readable_letters_only(self):
        name = unique_upload_name("uploads/x", "a" * 300 + ".jpeg")
        self.assertEqual(len(name), MAX_STORED_NAME_LENGTH)
        self.assertRegex(name, r"^uploads/x/a+-[0-9a-f]{32}\.jpeg$")
