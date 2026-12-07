"""Lazy UAMI-only Flow tokens; no CLI/default credentials or anonymous fallback."""
import asyncio
from base64 import b64decode
import binascii
import re
import time

from azure.core.exceptions import AzureError

from ..consumer.contracts import ContractError, strict_json


FLOW_AUDIENCE = "https://service.flow.microsoft.com/"
FLOW_SCOPE = "https://service.flow.microsoft.com/.default"


class NotificationAuthenticationError(ContractError):
    pass


class ManagedIdentityTokenProvider:
    async def __call__(self, authority):
        # The existing synchronous SDK avoids adding an async HTTP dependency.
        # Its zero-retry, bounded I/O completes and closes even if the caller's
        # outer deadline expires; cancellation never proceeds to webhook POST.
        return await asyncio.to_thread(self._get, authority)

    @staticmethod
    def _get(authority):
        from azure.identity import ManagedIdentityCredential
        try:
            with ManagedIdentityCredential(
                    client_id=authority.managed_identity_client_id,
                    retry_total=0, connection_timeout=3, read_timeout=5,
                    logging_enable=False) as credential:
                return credential.get_token(FLOW_SCOPE)
        except AzureError:
            raise NotificationAuthenticationError("watch_notifications_oauth_unavailable") from None


def checked_bearer(token, authority, *, now=None):
    """Consistency-check trusted SDK token claims, not a substitute JWT authenticator."""
    now = time.time() if now is None else now
    raw = getattr(token, "token", None)
    expires = getattr(token, "expires_on", None)
    if (type(raw) is not str or len(raw) > 16384
            or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", raw)
            or type(expires) is not int or expires <= now + 30):
        raise NotificationAuthenticationError("watch_notifications_oauth_token_invalid")
    try:
        part = raw.split(".")[1]
        claims = strict_json(b64decode(part + "=" * (-len(part) % 4), altchars=b"-_", validate=True))
    except (ContractError, binascii.Error, ValueError):
        raise NotificationAuthenticationError("watch_notifications_oauth_token_invalid") from None
    if (type(claims) is not dict or claims.get("aud") != FLOW_AUDIENCE
            or claims.get("tid") != authority.tenant_id or claims.get("oid") != authority.principal_object_id
            or claims.get("appid", claims.get("azp")) != authority.managed_identity_client_id
            or type(claims.get("exp")) is not int or claims["exp"] <= now + 30
            or ("nbf" in claims and (type(claims["nbf"]) is not int or claims["nbf"] > now + 30))):
        raise NotificationAuthenticationError("watch_notifications_oauth_claims_differ")
    return raw
