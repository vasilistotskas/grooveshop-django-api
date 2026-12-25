"""Every call to Meta's Graph API names one version, the installed SDK's."""

from allauth.socialaccount.providers.facebook import constants, views
from django.conf import settings
from facebook_business.apiconfig import ads_api_config

from meta_capi.client import MetaCapiClient


def test_the_version_is_the_one_the_sdk_speaks():
    """Fails when ``facebook-business`` moves to a new Graph API version:
    read Meta's changelog, then move ``META_GRAPH_API_VERSION`` with it."""
    assert settings.META_GRAPH_API_VERSION == ads_api_config["API_VERSION"]


def test_facebook_sign_in_calls_that_version():
    version = settings.META_GRAPH_API_VERSION
    assert constants.GRAPH_API_URL == f"https://graph.facebook.com/{version}"
    assert views.FacebookOAuth2Adapter.authorize_url == (
        f"https://www.facebook.com/{version}/dialog/oauth"
    )


def test_purchase_events_call_that_version():
    client = MetaCapiClient(pixel_id="1", access_token="token")
    assert client.api_version == settings.META_GRAPH_API_VERSION
