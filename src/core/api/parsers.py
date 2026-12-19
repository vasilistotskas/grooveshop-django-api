"""A form parser that refuses an absurd list index.

DRF reads a list out of a form body from keys such as ``items[0]name``:
``rest_framework.utils.html.parse_html_list`` matches the index with
``[0-9]+`` and calls ``int()`` on it. Python's integer-string limit
(``sys.get_int_max_str_digits``, 4,300 digits by default) makes that raise a
``ValueError`` nothing maps to a client error, so a urlencoded body with a
5,000-digit index answered 500. Every serializer list field reads a form body
through that function, so the refusal sits where every urlencoded body passes:
this parser, set in ``DEFAULT_PARSER_CLASSES``. The refusal is a DRF
``ParseError``, a coded 400.

The other body parsers need none. JSON has no list keys. A multipart body
cannot reach the limit: Django's multipart parser refuses a part whose headers
pass ``MAX_TOTAL_HEADER_SIZE`` (1,024 bytes), and the field name is in them, so
an index there has about 1,000 digits at most and ``int()`` accepts it. That
holds for the views that name a multipart parser themselves
(``builder.media_api``, ``contact.views``) as for the defaults.
"""

from __future__ import annotations

import re

from django.utils.translation import gettext as _
from djangorestframework_camel_case import parser as camel_case
from rest_framework.exceptions import ParseError

#: Most digits a bracketed list index may have. A form body carries at most
#: ``DATA_UPLOAD_MAX_NUMBER_FIELDS`` (10,000) fields and a client numbers its
#: items from 0, so a real index never passes 4 digits; this leaves room to
#: spare and stays far below the 4,300 at which ``int()`` fails.
MAX_LIST_INDEX_DIGITS = 6

LIST_INDEX_TOO_LONG = "list_index_too_long"

_BRACKETED_DIGITS = re.compile(r"\[([0-9]+)\]")


class CamelCaseFormParser(camel_case.CamelCaseFormParser):
    def parse(self, stream, media_type=None, parser_context=None):
        data = super().parse(stream, media_type, parser_context)
        # The key stays out of the message: it is client text.
        if any(
            len(digits) > MAX_LIST_INDEX_DIGITS
            for key in data
            for digits in _BRACKETED_DIGITS.findall(key)
        ):
            raise ParseError(
                _(
                    "A list index in the form body has more than "
                    "%(digits)d digits."
                )
                % {"digits": MAX_LIST_INDEX_DIGITS},
                code=LIST_INDEX_TOO_LONG,
            )
        return data
