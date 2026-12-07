"""Flow OAuth and explicit Anyone mode, entirely offline."""
import asyncio
from base64 import urlsafe_b64encode
from dataclasses import replace
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

from azure.core.exceptions import ClientAuthenticationError
import httpx
import pytest

from agentic_itops.consumer.contracts import ContractError, canonical, digest
from agentic_itops.watch_notifications.auth import (
    FLOW_AUDIENCE, FLOW_SCOPE, ManagedIdentityTokenProvider, NotificationAuthenticationError, checked_bearer,
)
from agentic_itops.watch_notifications.config import NotificationAuthority
from agentic_itops.watch_notifications.teams import TeamsWorkflowsAdapter
from tests.test_watch_notifications_teams import setup


TENANT = "11111111-1111-1111-1111-111111111111"
CLIENT = "22222222-2222-2222-2222-222222222222"
OBJECT = "33333333-3333-3333-3333-333333333333"


def oauth():
    config, document = setup()
    authority = config.authority
    authority.auth_mode = "oauth_managed_identity"
    authority.auth_identity = digest("approved-oauth-identity")
    authority.tenant_id, authority.managed_identity_client_id, authority.principal_object_id = TENANT, CLIENT, OBJECT
    document.update(auth_mode=authority.auth_mode, auth_identity_sha256=authority.auth_identity)
    return config, document


def token(**changes):
    expires = int(time.time()) + 3600
    claims = {"aud": FLOW_AUDIENCE, "tid": TENANT, "appid": CLIENT, "oid": OBJECT, "exp": expires}
    claims.update(changes)
    encode = lambda value: urlsafe_b64encode(canonical(value)).decode().rstrip("=")
    return SimpleNamespace(token=encode({"alg": "RS256"}) + "." + encode(claims) + ".offline_signature",
                           expires_on=expires)


def test_oauth_adds_bearer_and_exact_card_envelope_only_after_token_validation(caplog):
    config, document = oauth()
    access = token()
    provider = AsyncMock(return_value=access)
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(202, stream=httpx.ByteStream(b"accepted"))
    result = TeamsWorkflowsAdapter(token_provider=provider, transport=httpx.MockTransport(respond)).submit(
        config, document)
    assert result.outcome == "accepted"
    provider.assert_awaited_once_with(config.authority)
    assert len(requests) == 1 and requests[0].headers["Authorization"] == "Bearer " + access.token
    assert requests[0].method == "POST" and requests[0].content == canonical(document["card"])
    assert access.token not in caplog.text


@pytest.mark.parametrize("change", [
    {"aud": "https://service.flow.microsoft.com"},
    {"aud": "https://graph.microsoft.com/"},
    {"tid": CLIENT}, {"oid": CLIENT}, {"appid": OBJECT},
    {"exp": 1}, {"exp": True}, {"nbf": 99999999999},
])
def test_wrong_token_identity_audience_or_lifetime_never_falls_back_or_posts(change, monkeypatch):
    config, document = oauth()
    forbidden = Mock(side_effect=AssertionError("HTTP client must not be created"))
    monkeypatch.setattr("httpx.AsyncClient", forbidden)
    provider = AsyncMock(return_value=token(**change))
    result = TeamsWorkflowsAdapter(token_provider=provider).submit(config, document)
    assert result.outcome == "not_delivered" and result.code == "oauth_unavailable"
    forbidden.assert_not_called()
    provider.assert_awaited_once()


def test_token_error_is_sanitized_and_does_not_try_anonymous(monkeypatch):
    config, document = oauth()
    forbidden = Mock(side_effect=AssertionError("no HTTP on auth failure"))
    monkeypatch.setattr("httpx.AsyncClient", forbidden)
    provider = AsyncMock(side_effect=NotificationAuthenticationError("PRIVATE token signed URL"))
    result = TeamsWorkflowsAdapter(token_provider=provider).submit(config, document)
    assert "PRIVATE" not in str(result) and result.outcome == "not_delivered"
    forbidden.assert_not_called()


def test_anyone_never_requests_a_token_or_emits_authorization_header():
    config, document = setup()
    provider = AsyncMock(side_effect=AssertionError("Anyone must not acquire a token"))
    def respond(request):
        assert "Authorization" not in request.headers
        return httpx.Response(200, stream=httpx.ByteStream(b"ok"))
    assert TeamsWorkflowsAdapter(token_provider=provider, transport=httpx.MockTransport(respond)).submit(
        config, document).outcome == "accepted"
    provider.assert_not_awaited()


@pytest.mark.parametrize("change", ["disabled", "sender_disabled", "auth_mode_changed", "auth_identity_changed"])
def test_disabled_or_changed_auth_never_constructs_client_or_acquires_token(change, monkeypatch):
    config, document = oauth()
    if change == "disabled":
        config.enabled = False
    elif change == "sender_disabled":
        config.sender_enabled = False
    elif change == "auth_mode_changed":
        config.authority.auth_mode = "anonymous_signed_callback"
    else:
        config.authority.auth_identity = digest("replacement-principal")
    provider, forbidden = AsyncMock(), Mock(side_effect=AssertionError("network forbidden"))
    monkeypatch.setattr("httpx.AsyncClient", forbidden)
    with pytest.raises(ContractError):
        TeamsWorkflowsAdapter(token_provider=provider).submit(config, document)
    provider.assert_not_awaited()
    forbidden.assert_not_called()


@pytest.mark.parametrize("card", [
    {"type": "AdaptiveCard", "body": []},
    {"type": "message", "attachments": []},
    {"type": "message", "attachments": [{
        "contentType": "application/vnd.microsoft.card.adaptive",
        "contentUrl": "https://unapproved.invalid/card",
        "content": {"type": "AdaptiveCard"}}]},
])
def test_bare_or_wrong_adaptive_card_envelope_is_rejected_before_token(card):
    config, document = oauth()
    document.update(card=card, card_sha256=digest(card))
    provider = AsyncMock()
    with pytest.raises(ContractError, match="envelope_required"):
        TeamsWorkflowsAdapter(token_provider=provider).submit(config, document)
    provider.assert_not_awaited()


def test_managed_identity_provider_uses_exact_flow_scope_and_explicit_client_only(monkeypatch):
    config, _ = oauth()
    credential = MagicMock()
    credential.__enter__.return_value = credential
    credential.get_token.return_value = token()
    factory = Mock(return_value=credential)
    monkeypatch.setattr("azure.identity.ManagedIdentityCredential", factory)
    acquired = asyncio.run(ManagedIdentityTokenProvider()(config.authority))
    factory.assert_called_once_with(client_id=CLIENT, retry_total=0, connection_timeout=3,
                                    read_timeout=5, logging_enable=False)
    credential.get_token.assert_called_once_with("https://service.flow.microsoft.com/.default")
    assert FLOW_SCOPE == "https://service.flow.microsoft.com/.default"
    assert checked_bearer(acquired, config.authority) == acquired.token
    credential.__exit__.assert_called_once()


def test_managed_identity_provider_sanitizes_sdk_failure(monkeypatch):
    config, _ = oauth()
    factory = Mock(side_effect=ClientAuthenticationError("PRIVATE managed identity response"))
    monkeypatch.setattr("azure.identity.ManagedIdentityCredential", factory)
    with pytest.raises(NotificationAuthenticationError) as caught:
        asyncio.run(ManagedIdentityTokenProvider()(config.authority))
    assert "PRIVATE" not in str(caught.value)
    assert caught.value.__suppress_context__ is True


def test_authority_has_no_implicit_auth_mode_or_unpinned_oauth_identity():
    value = dict(approval_id=digest("approval"), build_sha256=digest("build"), scope_sha256=digest("scope"),
                 output_identity=digest("output"), destination_id=digest("destination"),
                 endpoint_sha256=digest("endpoint"), not_before="2026-09-21T22:00:00Z",
                 expires_at="2026-09-21T23:00:00Z")
    with pytest.raises(TypeError):
        NotificationAuthority(**value)
    for mode in ("", "anyone", "oauth_managed_identity"):
        with pytest.raises(ContractError):
            NotificationAuthority(**value, auth_mode=mode)
    anonymous = NotificationAuthority(**value, auth_mode="anonymous_signed_callback")
    with pytest.raises(ContractError):
        replace(anonymous, principal_object_id=OBJECT)
    approved = NotificationAuthority(**value, auth_mode="oauth_managed_identity",
                                     tenant_id=TENANT, managed_identity_client_id=CLIENT,
                                     principal_object_id=OBJECT)
    assert approved.identity != anonymous.identity and approved.auth_identity != anonymous.auth_identity
    assert replace(approved, principal_object_id=TENANT).auth_identity != approved.auth_identity


def test_revocation_while_acquiring_token_is_rechecked_before_any_workflow_client(monkeypatch):
    config, document = oauth()
    authorized = [True]
    async def acquire(_):
        authorized[0] = False
        return token()
    forbidden = Mock(side_effect=AssertionError("no HTTP after revocation"))
    monkeypatch.setattr("httpx.AsyncClient", forbidden)
    result = TeamsWorkflowsAdapter(token_provider=acquire).submit(
        config, document, before_post=lambda: authorized[0])
    assert result.outcome == "cancelled" and result.code == "authorization_revoked"
    forbidden.assert_not_called()
