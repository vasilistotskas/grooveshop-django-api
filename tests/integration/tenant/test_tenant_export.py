"""What a store's export leaves out: whoever holds the key of an open session
is signed in as its customer."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from allauth.usersessions.models import UserSession
from django.contrib.sessions.models import Session

from tenant.lifecycle import export_tenant_data
from tests.utils.login import signed_in_token
from tests.utils.staff import store_tenant
from user.factories.account import UserAccountFactory
from user.models.login_token import LoginToken

pytestmark = pytest.mark.django_db


def test_the_export_names_no_open_session(settings, tmp_path):
    settings.PRIVATE_MEDIA_ROOT = str(tmp_path)
    account = UserAccountFactory()
    signed_in_token(account)
    session_key = Session.objects.get().session_key
    assert LoginToken.objects.filter(session_key=session_key).exists()
    UserSession.objects.create(
        user=account, session_key=session_key, ip="203.0.113.7", user_agent="ua"
    )

    path = Path(export_tenant_data(store_tenant("export_sessions")))

    assert tmp_path in path.parents
    text = path.read_text(encoding="utf-8")
    models = {row["model"] for row in json.loads(text)}
    assert "user.useraccount" in models
    assert not models & {
        "sessions.session",
        "usersessions.usersession",
        "user.logintoken",
    }
    assert session_key not in text
