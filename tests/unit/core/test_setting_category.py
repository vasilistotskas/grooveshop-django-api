import pytest

from admin.system import setting_category


@pytest.mark.parametrize(
    ("name", "category"),
    [
        ("CONTACT_RETENTION_DAYS", "Emails & Engagement"),
        ("CONTACT_ATTACHMENTS_RETENTION_DAYS", "Emails & Engagement"),
        ("CONTACT_EMAIL", "Emails & Engagement"),
        ("ADMIN_LOG_RETENTION_DAYS", "Admin History"),
        ("UNREFERENCED_FILES_DELETE_ENABLED", "Uploaded files"),
    ],
)
def test_contact_settings_are_categorised(name, category):
    assert setting_category(name) == category


@pytest.mark.parametrize(
    "name",
    [
        "BLOG_COMMENTS_ENABLED",
        "BLOG_COVER_CROP_POSITION",
        "BLOG_FAQ_FIRST_OPEN_ENABLED",
        "BLOG_LISTEN_ENABLED",
        "BLOG_READING_AIDS_ENABLED",
        "NEWS_SITEMAP_ENABLED",
    ],
)
def test_blog_settings_are_storefront_ui(name):
    assert setting_category(name) == "Storefront UI"
