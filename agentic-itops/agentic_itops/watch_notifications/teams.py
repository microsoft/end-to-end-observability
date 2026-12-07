"""Teams Workflows webhook submission; HTTP acceptance is never posting evidence."""
from dataclasses import dataclass
from contextlib import contextmanager
from contextvars import ContextVar
import asyncio
import logging
import time

import httpx

from ..consumer.contracts import canonical, digest
from .config import endpoint_identity, require
from .auth import ManagedIdentityTokenProvider, NotificationAuthenticationError, checked_bearer


_NOTIFICATION_HTTP = ContextVar("watch_notification_http", default=False)


@contextmanager
def _redacted_http_log():
    class RedactWorkflowRequest(logging.Filter):
        def filter(self, record):
            if not _NOTIFICATION_HTTP.get():
                return True
            if record.name.startswith("httpcore."):
                # httpcore DEBUG response-header traces can echo signed URLs.
                record.msg, record.args = "watch_workflow_transport_trace_redacted", ()
                return True
            if type(record.args) is tuple:
                record.args = tuple("[workflow-endpoint-redacted]" if isinstance(arg, httpx.URL)
                                    else arg for arg in record.args)
            return True
    loggers = [logging.getLogger(name) for name in (
        "httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2",
        "httpcore.proxy", "httpcore.socks",
    )]
    guard, token = RedactWorkflowRequest(), _NOTIFICATION_HTTP.set(True)
    for logger in loggers:
        logger.addFilter(guard)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeFilter(guard)
        _NOTIFICATION_HTTP.reset(token)


@dataclass(frozen=True)
class DeliveryResult:
    outcome: str
    code: str
    http_status: int | None = None

    def __post_init__(self):
        pairs = {
            ("accepted", "http_2xx"), ("not_delivered", "connect_failed"),
            ("not_delivered", "pool_timeout"), ("uncertain", "transport_ambiguous"),
            ("uncertain", "http_non_success"), ("uncertain", "response_limit"),
            ("uncertain", "response_deadline"),
            ("not_delivered", "oauth_unavailable"),
            ("cancelled", "authorization_revoked"),
        }
        require((self.outcome, self.code) in pairs, "transport_result_invalid")
        require(self.http_status is None or type(self.http_status) is int and 100 <= self.http_status <= 599,
                "transport_status_invalid")
        require((self.code == "http_2xx") == (
            self.http_status is not None and 200 <= self.http_status < 300 and self.outcome == "accepted"),
            "transport_acceptance_invalid")

    def document(self):
        return dict(self.__dict__)


class TeamsWorkflowsAdapter:
    """Injected MockTransport is supported for offline tests; no ambient proxies/retries."""
    def __init__(self, *, transport=None, monotonic=time.monotonic, token_provider=None):
        self.transport, self.monotonic = transport, monotonic
        self.token_provider = token_provider or ManagedIdentityTokenProvider()

    def submit(self, config, document, *, before_post=None):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            require(False, "synchronous_adapter_requires_worker_thread")
        return asyncio.run(self.submit_async(config, document, before_post=before_post))

    async def submit_async(self, config, document, *, before_post=None):
        require(before_post is None or callable(before_post), "dispatch_guard_invalid")
        require(config.enabled and config.sender_enabled and config.authority is not None,
                "sender_disabled")
        require(config.endpoint is not None
                and endpoint_identity(config.endpoint) == document["endpoint_sha256"]
                and document["endpoint_sha256"] == config.authority.endpoint_sha256
                and document["destination_id"] == config.authority.destination_id
                and document.get("auth_mode") == config.authority.auth_mode
                and document.get("auth_identity_sha256") == config.authority.auth_identity
                and document["card_sha256"] == digest(document["card"]), "dispatch_binding_differs")
        require(config.authority.auth_mode in ("oauth_managed_identity", "anonymous_signed_callback"),
                "auth_mode_required")
        body = canonical(document["card"])
        require(len(body) <= 24000, "card_too_large")
        card = document["card"]
        require(type(card) is dict and set(card) == {"type", "attachments"}
                and card["type"] == "message" and type(card["attachments"]) is list
                and len(card["attachments"]) == 1, "workflow_message_envelope_required")
        attachment = card["attachments"][0]
        require(type(attachment) is dict and set(attachment) == {"contentType", "contentUrl", "content"}
                and attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
                and attachment["contentUrl"] is None and type(attachment["content"]) is dict
                and attachment["content"].get("type") == "AdaptiveCard",
                "workflow_message_envelope_required")
        deadline = self.monotonic() + 15
        try:
            with _redacted_http_log():
                async with asyncio.timeout(15):
                    headers = {"Content-Type": "application/json", "Accept": "application/json",
                               "Accept-Encoding": "identity"}
                    if config.authority.auth_mode == "oauth_managed_identity":
                        token = await self.token_provider(config.authority)
                        headers["Authorization"] = "Bearer " + checked_bearer(token, config.authority)
                    if before_post is not None and before_post() is not True:
                        return DeliveryResult("cancelled", "authorization_revoked")
                    return await self._post(config, body, headers, deadline)
        except NotificationAuthenticationError:
            return DeliveryResult("not_delivered", "oauth_unavailable")
        except TimeoutError:
            return DeliveryResult("uncertain", "response_deadline")
        except httpx.PoolTimeout:
            return DeliveryResult("not_delivered", "pool_timeout")
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return DeliveryResult("not_delivered", "connect_failed")
        except httpx.TransportError:
            # Write/read timeout, lost response, protocol error: submission may have happened.
            return DeliveryResult("uncertain", "transport_ambiguous")

    async def _post(self, config, body, headers, deadline):
        async with httpx.AsyncClient(
                transport=self.transport or httpx.AsyncHTTPTransport(retries=0),
                trust_env=False, follow_redirects=False,
                timeout=httpx.Timeout(10, connect=5, pool=1)) as client:
            async with client.stream("POST", config.endpoint, content=body, headers=headers) as response:
                size = 0
                async for chunk in response.aiter_raw(chunk_size=1024):
                    size += len(chunk)
                    if size > 8192:
                        return DeliveryResult("uncertain", "response_limit", response.status_code)
                    if self.monotonic() > deadline:
                        return DeliveryResult("uncertain", "response_deadline", response.status_code)
                if 200 <= response.status_code < 300:
                    return DeliveryResult("accepted", "http_2xx", response.status_code)
                return DeliveryResult("uncertain", "http_non_success", response.status_code)
