"""Run privacy policy migrations against the same tenant and live pages."""

from django.db import connection

from page_config.models import ContentPage, ContentPageTranslation
from tenant.models import Tenant, TenantDomain
from tests.utils.staff import store_tenant

SCHEMA = "a-real-tenant"
HOST = "a-real-tenant.example.gr"
STORE = "A Real Tenant"
LANGUAGES = ("el", "en")


class _FakeConnection:
    def __init__(self, schema_name: str):
        self.schema_name = schema_name
        self.alias = connection.alias

    def cursor(self):
        return connection.cursor()


class SchemaEditor:
    def __init__(self, schema_name: str):
        self.connection = _FakeConnection(schema_name)


def make_tenant() -> Tenant:
    tenant = store_tenant(
        SCHEMA, name=STORE, store_name=STORE, loyalty_enabled=True
    )
    TenantDomain.objects.create(tenant=tenant, domain=HOST, is_primary=True)
    return tenant


def render(body: str) -> str:
    return body.replace("{site_host}", HOST).replace("{store_name}", STORE)


def seed(*texts: tuple[str, str], revision: int | None) -> ContentPage:
    page = ContentPage.objects.create(
        slug="privacy", is_published=True, legal_text_revision=revision
    )
    for language, body in texts:
        ContentPageTranslation.objects.create(
            master=page, language_code=language, title="T", body=body
        )
    return page


def stored() -> tuple[dict[str, str], int | None]:
    page = ContentPage.objects.get(slug="privacy")
    return (
        dict(page.translations.values_list("language_code", "body")),
        page.legal_text_revision,
    )
