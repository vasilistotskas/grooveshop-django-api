import re
import unicodedata
import uuid
from pathlib import PurePosixPath
from typing import Any

from django.utils.deconstruct import deconstructible

from core.greeklish import greek_to_greeklish

MAX_FILENAME_LENGTH = 50

#: The longest name an upload is stored under, its folder included: the
#: ``max_length`` of a ``FileField`` that sets none, the shortest there is.
MAX_STORED_NAME_LENGTH = 100

_RANDOM_PART_RE = re.compile(r"-[0-9a-f]{32}$")
#: The dot and the longest extension a stored image has reason to carry.
MAX_SUFFIX_LENGTH = 10

_UNSAFE_STEM_RE = re.compile(r"[^A-Za-z0-9_.-]")
_UNSAFE_EXTENSION_RE = re.compile(r"[^A-Za-z0-9]")
_DOTS_RE = re.compile(r"\.+")


def sanitize_filename(filename: str) -> str:
    """A storage-safe ASCII name for an uploaded file.

    Keeps the extension whatever happens to the rest: the name used to
    be reduced as one string, so ``εικόνα.png`` lost every letter,
    became ``.png``, had its dot stripped and was stored as a file
    called ``png`` — an image URL that no longer said it was an image.

    Greek is transliterated (the stores are Greek, and so are most
    upload names) and accents are folded, so the stem stays readable. A
    stem with nothing left after that gets a random one; a file has to
    be called something.
    """
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    stem, _, extension = name.lstrip(".").rpartition(".")
    if not stem:
        stem, extension = extension, ""

    extension = _UNSAFE_EXTENSION_RE.sub("", extension)
    ascii_stem = (
        unicodedata.normalize("NFKD", greek_to_greeklish(stem))
        .encode("ascii", "ignore")
        .decode()
    )
    stem = _DOTS_RE.sub(".", _UNSAFE_STEM_RE.sub("", ascii_stem)).strip(".")

    suffix = f".{extension}" if extension else ""
    stem = stem[: MAX_FILENAME_LENGTH - len(suffix)].rstrip(".")
    return f"{stem or uuid.uuid4().hex[:12]}{suffix}"


def readable_file_name(name: str) -> str:
    """What a person reads of a stored file's name: without its folder and
    without the random part ``unique_upload_name`` gave it."""
    path = PurePosixPath(name)
    return f"{_RANDOM_PART_RE.sub('', path.stem)}{path.suffix}"


def unique_upload_name(folder: str, filename: str) -> str:
    """``<folder>/<readable part>-<random><extension>`` for a new upload.

    A name is never given to a second file: one freed by a deletion would
    otherwise be taken by the next upload called the same, and every cache
    that holds the old image (media-stream, the CDN, a browser) would go on
    showing it under the new one's address. A name too long for its column
    loses the end of its readable part, never the random one, which the
    storage would cut (``Storage.get_available_name``). A copy of a stored
    file (a library image used as a post's cover) gets a random part of its
    own, not a second one.
    """
    path = PurePosixPath(readable_file_name(filename))
    # What follows a dot in a longer name is no extension.
    suffix = path.suffix if len(path.suffix) <= MAX_SUFFIX_LENGTH else ""
    unique = f"-{uuid.uuid4().hex}{suffix}"
    room = MAX_STORED_NAME_LENGTH - len(f"{folder}/{unique}")
    return f"{folder}/{path.stem[: max(room, 0)]}{unique}"


@deconstructible
class UniqueUploadTo:
    """The ``upload_to`` of every public file field that keeps the name its
    file was uploaded with (``unique_upload_name``).

    The field and not the storage decides, because some names have to stay as
    given: the demo store finds its images by theirs, and a profile photo's
    holds no word of the upload's (``user_photo_upload_to``).
    """

    def __init__(self, folder: str) -> None:
        self.folder = folder

    def __call__(self, instance: Any, filename: str) -> str:
        return unique_upload_name(self.folder, filename)
