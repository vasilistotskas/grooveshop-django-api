from allauth.socialaccount.providers import registry


def test_every_installed_provider_signs_a_shopper_in_with_a_token():
    """A provider without the token flow is one no shopper can use.

    Only allauth's app client is mounted (``HEADLESS_CLIENTS``): the
    storefront runs the provider's OAuth itself and hands the token to
    ``provider/token``. The redirect flow keeps its state in a session no
    browser cookie points to, so installing a redirect-only provider would
    offer a sign-in that cannot finish.
    """
    unusable = [
        provider.id
        for provider in registry.get_class_list()
        if not provider.supports_token_authentication
    ]

    assert unusable == []
