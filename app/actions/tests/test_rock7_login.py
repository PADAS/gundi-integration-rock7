"""A failed Rock7 login must not carry the password out of the client.

The login posts the password as the form field `p`. httpx keeps the request on
every error it raises, and the action runner copies a failed request's body
into the IntegrationActionFailed event shown in the portal's activity log.
"""
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from app.actions import handlers, rock7_client
from app.actions.configurations import ServiceCredentialsConfig
from app.actions.rock7_client import (
    Rock7AuthError,
    Rock7ConnectionError,
    Rock7ResponseError,
    rock7_session,
)
from app.services import action_runner
from app.services.errors import (
    IntegrationAuthError,
    IntegrationBadResponseError,
    IntegrationConnectionError,
)

USERNAME = "alice"
PASSWORD = "hunter2-very-secret"
# The fixture below replaces httpx.AsyncClient, so keep the class itself.
AsyncClient = httpx.AsyncClient


def _refuse_connection(request):
    raise httpx.ConnectError("connection refused", request=request)


def _time_out(request):
    raise httpx.ReadTimeout("timed out", request=request)


@pytest.fixture
def rock7_answers(monkeypatch):
    """Make the client's httpx session answer every request with `handler`."""
    def install(handler):
        monkeypatch.setattr(
            rock7_client.httpx,
            "AsyncClient",
            lambda *args, **kwargs: AsyncClient(transport=httpx.MockTransport(handler)),
        )

    return install


def _assert_carries_no_request(error):
    assert not hasattr(error, "request")
    assert not hasattr(error, "response")
    assert error.__cause__ is None
    # No httpx error may be reachable from it, even as implicit context.
    assert error.__context__ is None or error.__suppress_context__
    assert PASSWORD not in str(error)
    assert PASSWORD not in repr(error)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler, expected_error, expected_status",
    [
        (lambda request: httpx.Response(401), Rock7AuthError, 401),
        (lambda request: httpx.Response(403), Rock7AuthError, 403),
        (lambda request: httpx.Response(500), Rock7ResponseError, 500),
        (lambda request: httpx.Response(503), Rock7ResponseError, 503),
        (_refuse_connection, Rock7ConnectionError, None),
        (_time_out, Rock7ConnectionError, None),
    ],
)
async def test_a_failed_login_raises_an_error_without_the_login_request(
    rock7_answers, handler, expected_error, expected_status
):
    rock7_answers(handler)

    with pytest.raises(expected_error) as raised:
        async with rock7_session(USERNAME, PASSWORD):
            pytest.fail("the session must not open when the login fails")

    assert raised.value.status_code == expected_status
    _assert_carries_no_request(raised.value)


@pytest.mark.asyncio
async def test_a_successful_login_yields_the_session_and_posts_the_credentials(rock7_answers):
    seen = []

    def accept(request):
        seen.append(request)
        return httpx.Response(200)

    rock7_answers(accept)

    async with rock7_session(USERNAME, PASSWORD) as session:
        assert isinstance(session, AsyncClient)

    assert len(seen) == 1
    assert str(seen[0].url) == rock7_client.LOGIN_URL
    assert f"u={USERNAME}" in seen[0].content.decode()
    assert f"p={PASSWORD}" in seen[0].content.decode()


@pytest.mark.asyncio
async def test_an_error_after_login_is_not_reported_as_a_login_failure(rock7_answers):
    rock7_answers(lambda request: httpx.Response(200))

    with pytest.raises(ValueError, match="later failure"):
        async with rock7_session(USERNAME, PASSWORD):
            raise ValueError("later failure")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler, expected_error, expected_status",
    [
        (lambda request: httpx.Response(401), IntegrationAuthError, 401),
        (lambda request: httpx.Response(502), IntegrationBadResponseError, 502),
        (_refuse_connection, IntegrationConnectionError, None),
    ],
)
async def test_the_handler_reports_a_failed_login_in_the_runners_terms(
    rock7_answers, handler, expected_error, expected_status
):
    rock7_answers(handler)
    auth_config = ServiceCredentialsConfig(username=USERNAME, password=PASSWORD)

    with pytest.raises(expected_error) as raised:
        async with handlers.authenticated_session(auth_config):
            pytest.fail("the session must not open when the login fails")

    assert raised.value.status_code == expected_status
    assert not hasattr(raised.value, "request")
    assert PASSWORD not in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler",
    [lambda request: httpx.Response(500), lambda request: httpx.Response(401), _time_out],
)
async def test_the_failure_event_for_a_failed_login_does_not_hold_the_password(
    mocker, rock7_answers, handler
):
    rock7_answers(handler)
    publish_event = mocker.patch.object(action_runner, "publish_event", AsyncMock())
    auth_config = ServiceCredentialsConfig(username=USERNAME, password=PASSWORD)

    try:
        async with handlers.authenticated_session(auth_config):
            pytest.fail("the session must not open when the login fails")
    except Exception as e:
        response = await action_runner._handle_error(
            e, integration_id="779ff3ab-5589-4f4c-9e0a-ae8d6c9edff0", action_id="fetch_locations",
            classify_heuristics=True,
        )

    event = publish_event.call_args.kwargs["event"]
    published = event.json()
    assert PASSWORD not in published
    assert PASSWORD not in response.body.decode()
    payload = json.loads(published)["payload"]
    assert not payload.get("request_data")
    assert not payload.get("request_url")
