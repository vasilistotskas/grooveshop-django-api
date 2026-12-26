"""What two items of the privacy policy say, held to what the code does: the
log of the store's emails (revisions 9 and 10) and what an order keeps of the
visit it came from (revision 11)."""

import pytest

from core.utils.sanitize import sanitize_html
from page_config.legal_texts import (
    PRIVACY,
    PRIVACY_EMAIL_LOG,
    PRIVACY_EMAIL_LOG_PURPOSE,
    PRIVACY_ORDER_ATTRIBUTION,
)


class TestEmailLog:
    """Revisions 9 and 10: the log of the store's emails, in the retention
    list and among the purposes."""

    @pytest.mark.parametrize(
        ("language", "basis"),
        [
            ("el", "(άρθρο 6 παρ. 1 στοιχ. στ΄ ΓΚΠΔ)."),
            ("en", "(Article 6(1)(f) GDPR)."),
        ],
    )
    def test_its_purpose_and_legal_basis_stand_among_the_purposes(
        self, language, basis
    ):
        """GDPR art. 13(1)(c) and (d)."""
        purposes = PRIVACY[language].split('<section id="purposes">')[1]
        item = PRIVACY_EMAIL_LOG_PURPOSE[language]

        assert item in purposes.split("</section>")[0]
        assert basis in item
        assert sanitize_html(item) == item

    @pytest.mark.parametrize(
        ("language", "stays"),
        [
            ("el", ("μέχρι να αρθεί ο αποκλεισμός", "πότε άρθηκε")),
            ("en", ("until the block is lifted", "when it was lifted")),
        ],
    )
    def test_says_what_outlives_the_log(self, language, stays):
        """``EmailSuppression`` until it is removed, then the time of the
        removal by the address's hash (``EmailSuppressionRemoval``)."""
        for fact in stays:
            assert fact in PRIVACY_EMAIL_LOG_PURPOSE[language], fact

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_stands_in_the_retention_list(self, language):
        retention = PRIVACY[language].split('<section id="retention">')[1]
        assert PRIVACY_EMAIL_LOG[language] in retention.split("</ul>")[0]

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_survives_sanitization_byte_for_byte(self, language):
        item = PRIVACY_EMAIL_LOG[language]
        assert sanitize_html(item) == item


class TestOrderAttribution:
    """Revision 11: what an order keeps of the visit it came from."""

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_stands_among_the_categories(self, language):
        categories = PRIVACY[language].split('<section id="data-categories">')
        item = PRIVACY_ORDER_ATTRIBUTION[language]

        assert item in categories[1].split("</section>")[0]
        assert sanitize_html(item) == item

    @pytest.mark.parametrize(
        ("language", "consent", "facts"),
        [
            (
                "el",
                "Αν έχετε δεχθεί τα cookies",
                (
                    "άρθρο 6 παρ. 1 στοιχ. στ΄",
                    "άρθρο 21",
                    "μόνο στην καρτέλα",
                    "μπορεί να περιέχει και κάτι που σας προσδιορίζει",
                ),
            ),
            (
                "en",
                "If you have accepted statistics",
                (
                    "Article 6(1)(f)",
                    "Article 21",
                    "only in your browser's tab",
                    "may contain something that identifies you",
                ),
            ),
        ],
    )
    def test_the_channel_is_kept_without_consent(
        self, language, consent, facts
    ):
        """``OrderAttribution`` is written for every order, so its basis is
        no consent; what follows it needs one."""
        channel, visit = PRIVACY_ORDER_ATTRIBUTION[language].split("</li><li>")

        assert (consent in channel, visit.startswith(consent)) == (False, True)
        for fact in facts:
            assert fact in channel, fact
