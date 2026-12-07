"""Server-side Watch viewer authorization evidence without identities or tokens."""
from __future__ import annotations

import hashlib
import logging
import os
import sys
from datetime import datetime, timezone
from uuid import uuid4

from flask import after_this_request, g, request

from .review.contracts import ReviewError

PROCESS_STARTED_UTC = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
PROCESS_NONCE = uuid4().hex[:12]
LOGGER = logging.getLogger("agentic_itops.watch_authz")
if not LOGGER.handlers:
    # Independent of root/Gunicorn configuration so the docker log always records decisions.
    _handler = logging.StreamHandler(sys.stderr)
    _handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    LOGGER.addHandler(_handler)
    LOGGER.setLevel(logging.WARNING)
    LOGGER.propagate = False
_ANNOUNCED = set()


def viewer_policy_sha256(allowed):
    return hashlib.sha256("\n".join(sorted(allowed)).encode()).hexdigest()


def announce(allowed, surface):
    policy = viewer_policy_sha256(allowed)
    if (surface, policy) not in _ANNOUNCED:
        _ANNOUNCED.add((surface, policy))
        LOGGER.warning("watch_authz_config surface=%s viewer_sha=%s viewers=%d pid=%d "
                       "process=%s started=%s", surface, policy, len(allowed), os.getpid(),
                       PROCESS_NONCE, PROCESS_STARTED_UTC)
    return policy


def authorize(allowed, policy, surface):
    permitted = g.principal.oid in allowed
    fields = ("surface=%s method=%s path=%s viewer_sha=%s pid=%d process=%s arr=%s" % (
        surface, request.method, _bounded(request.full_path), policy, os.getpid(), PROCESS_NONCE,
        _bounded(request.headers.get("X-ARR-LOG-ID", "-"), 64)))
    LOGGER.warning("watch_authz decision=%s %s", "allow" if permitted else "deny", fields)

    @after_this_request
    def _final_status(response):
        LOGGER.warning("watch_authz_response status=%d %s", response.status_code, fields)
        return response

    if not permitted:
        raise ReviewError("watch scope forbidden", 403)


def _bounded(value, limit=300):
    text = "".join(ch if 32 < ord(ch) < 127 else "_" for ch in str(value))
    return text[:limit] or "-"
