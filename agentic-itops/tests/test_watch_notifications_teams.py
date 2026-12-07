"""No sockets: fault injection through the existing httpx MockTransport."""
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest
from agentic_itops.watch_notifications.config import endpoint_identity
from agentic_itops.watch_notifications.teams import TeamsWorkflowsAdapter
from tests.test_watch_notifications_store import ENDPOINT


def setup():
    config = SimpleNamespace(enabled=True, sender_enabled=True, endpoint=ENDPOINT,
                             authority=SimpleNamespace(endpoint_sha256=digest(ENDPOINT),
                                                       auth_mode="anonymous_signed_callback",
                                                       auth_identity=digest("anonymous-auth"),
                                                       destination_id=digest("destination")))
    card = {"type": "message", "attachments": [{
        "contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None,
        "content": {"type": "AdaptiveCard", "version": "1.2", "body": []}}]}
    document = {"endpoint_sha256": digest(ENDPOINT), "destination_id": digest("destination"),
                "auth_mode": config.authority.auth_mode, "auth_identity_sha256": config.authority.auth_identity,
                "card": card, "card_sha256": digest(card)}
    return config, document


@pytest.mark.parametrize("status,outcome", [
    (200, "accepted"), (202, "accepted"), (204, "accepted"), (301, "uncertain"),
    (302, "uncertain"), (400, "uncertain"), (401, "uncertain"), (403, "uncertain"),
    (404, "uncertain"), (408, "uncertain"), (429, "uncertain"), (500, "uncertain"), (503, "uncertain"),
])
def test_http_acknowledgement_is_not_posting_and_redirects_never_followed(status, outcome):
    config, document = setup()
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(status, headers={"Location": "https://unapproved.invalid/PRIVATE"},
                              stream=httpx.ByteStream(canonical({"posted": True, "messageId": "UNTRUSTED"})))
    result = TeamsWorkflowsAdapter(transport=httpx.MockTransport(respond)).submit(config, document)
    assert result.outcome == outcome
    assert len(requests) == 1
    assert str(requests[0].url) == ENDPOINT
    assert "Authorization" not in requests[0].headers
    assert "posted" not in result.document()
    assert "PRIVATE" not in str(result.document())


@pytest.mark.parametrize("error,outcome", [
    (httpx.ConnectError, "not_delivered"), (httpx.ConnectTimeout, "not_delivered"),
    (httpx.PoolTimeout, "not_delivered"), (httpx.ReadTimeout, "uncertain"),
    (httpx.ReadError, "uncertain"), (httpx.WriteTimeout, "uncertain"),
    (httpx.WriteError, "uncertain"), (httpx.RemoteProtocolError, "uncertain"),
])
def test_network_faults_are_conservative_and_sanitized(error, outcome):
    config, document = setup()
    def fail(request):
        raise error("PRIVATE credential and request " + ENDPOINT, request=request)
    result = TeamsWorkflowsAdapter(transport=httpx.MockTransport(fail)).submit(config, document)
    assert result.outcome == outcome
    assert "PRIVATE" not in str(result)
    assert ENDPOINT not in str(result.document())


@pytest.mark.parametrize("endpoint", [
    "http://example.invalid/trigger", "https://user:PRIVATE@example.invalid/trigger",
    "https://example.invalid/", "https://example.invalid/trigger#PRIVATE",
    "https://example.invalid:444/trigger", "https://example.invalid:bad/PRIVATE",
    "https://example.invalid/trig ger",
    "https://webhook.office.com/webhookb2/PRIVATE",
    "https://127.0.0.1/workflows/test/triggers/manual/paths/invoke",
])
def test_invalid_endpoint_has_sanitized_error(endpoint):
    with pytest.raises(ContractError) as error:
        endpoint_identity(endpoint)
    assert "PRIVATE" not in str(error.value)
    assert endpoint not in str(error.value)


@pytest.mark.parametrize("change", ["disable", "sender", "endpoint", "destination", "body"])
def test_adapter_checks_authority_before_any_transport_call(change):
    config, document = setup()
    transport = Mock(side_effect=AssertionError("network forbidden"))
    if change == "disable":
        config.enabled = False
    elif change == "sender":
        config.sender_enabled = False
    elif change == "endpoint":
        config.endpoint = ENDPOINT + "different"
    elif change == "destination":
        document["destination_id"] = digest("different")
    else:
        document["card"]["type"] = "changed"
    with pytest.raises(ContractError):
        TeamsWorkflowsAdapter(transport=httpx.MockTransport(transport)).submit(config, document)
    transport.assert_not_called()


def test_response_and_request_bytes_are_bounded():
    config, document = setup()
    result = TeamsWorkflowsAdapter(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, stream=httpx.ByteStream(b"x" * 8193)))).submit(config, document)
    assert result.outcome == "uncertain" and result.code == "response_limit"
    document["card"]["extra"] = "x" * 24001
    document["card_sha256"] = digest(document["card"])
    with pytest.raises(ContractError, match="card_too_large"):
        TeamsWorkflowsAdapter(transport=httpx.MockTransport(
            lambda _: (_ for _ in ()).throw(AssertionError("network forbidden")))).submit(config, document)


def test_elapsed_response_deadline_is_uncertain():
    config, document = setup()
    times = iter([0, 16])
    result = TeamsWorkflowsAdapter(transport=httpx.MockTransport(
        lambda _: httpx.Response(202, stream=httpx.ByteStream(b"response"))),
        monotonic=lambda: next(times)).submit(config, document)
    assert result.code == "response_deadline"


def test_httpx_info_logging_cannot_reveal_signed_workflow_url(caplog):
    import logging
    config, document = setup()
    with caplog.at_level(logging.INFO, logger="httpx"):
        result = TeamsWorkflowsAdapter(transport=httpx.MockTransport(
            lambda _: httpx.Response(202, stream=httpx.ByteStream(b"ok")))).submit(config, document)
    assert result.outcome == "accepted"
    assert "PRIVATE" not in caplog.text and ENDPOINT not in caplog.text
    assert "workflow-endpoint-redacted" in caplog.text


def test_total_deadline_cancels_even_before_response_headers(monkeypatch):
    import asyncio
    from agentic_itops.watch_notifications import teams
    original = asyncio.timeout
    monkeypatch.setattr(teams.asyncio, "timeout", lambda _: original(.01))
    config, document = setup()
    async def delayed(_):
        await asyncio.sleep(5)
        raise AssertionError("total deadline did not cancel submission")
    result = TeamsWorkflowsAdapter(transport=httpx.MockTransport(delayed)).submit(config, document)
    assert result.outcome == "uncertain" and result.code == "response_deadline"


def test_httpcore_debug_headers_cannot_echo_workflow_secrets(caplog):
    import logging
    config, document = setup()
    logger = logging.getLogger("httpcore.http11")
    def respond(_):
        logger.debug("receive_response_headers.complete %s", {"location": ENDPOINT})
        return httpx.Response(302, stream=httpx.ByteStream(b"PRIVATE"))
    with caplog.at_level(logging.DEBUG, logger="httpcore.http11"):
        result = TeamsWorkflowsAdapter(transport=httpx.MockTransport(respond)).submit(config, document)
    assert result.outcome == "uncertain"
    assert "PRIVATE" not in caplog.text and ENDPOINT not in caplog.text
    assert "transport_trace_redacted" in caplog.text
