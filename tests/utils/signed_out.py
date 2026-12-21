from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import HttpRequest, HttpResponse
from django.test import RequestFactory


def signed_out_request() -> HttpRequest:
    """A signed-out POST with a session, as a sign-in code or a link from
    the mailbox arrives."""
    request = RequestFactory().post("/")
    request.user = AnonymousUser()
    SessionMiddleware(lambda _: HttpResponse()).process_request(request)
    return request
