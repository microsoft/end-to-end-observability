"""Allowlisted SQL diagnostics: never log provider messages or tracebacks."""
import logging
import re

from ..consumer.contracts import canonical


LOGGER = logging.getLogger("agentic_itops.watch.sql")


def sql_failure_metadata(error):
    parts = []
    current, seen = error, set()
    # mssql-python maps native SQLSTATE errors with ``raise ... from None``.
    # The suppressed context can retain codes removed from the mapped message.
    for _ in range(4):
        if not isinstance(current, BaseException) or id(current) in seen:
            break
        seen.add(id(current))
        for name in ("driver_error", "ddbc_error", "sqlstate", "sql_state", "native_error", "native_code"):
            value = getattr(current, name, None)
            if type(value) in (str, int):
                parts.append((name, str(value)[:8192]))
        for value in getattr(current, "args", ())[:4]:
            if type(value) in (str, int):
                parts.append(("argument", str(value)[:8192]))
        cause = getattr(current, "__cause__", None)
        current = cause if cause is not None else getattr(current, "__context__", None)
    text = " ".join(value for _, value in parts)
    lowered = text.lower()
    categories = {
        "authentication": ("login failed", "authentication failed", "token expired", "access token"),
        "permission": ("permission was denied", "permission denied", "not authorized"),
        "schema": ("invalid object", "invalid column", "no such table", "no such column"),
        "driver": ("driver not found", "driver manager", "data source name", "no results",
                   "not a query", "no result set"),
        "connection": ("connection failed", "connection refused", "server was not found",
                       "communication link failure", "network-related"),
        "timeout": ("timeout", "timed out"),
        "syntax": ("incorrect syntax", "syntax error"),
        "parameter": ("parameter",),
        "transaction": ("transaction", "deadlock"),
        "constraint": ("constraint", "duplicate key"),
    }
    states = set(re.findall(r"(?:SQLState|SQLSTATE)\s*[=:]\s*([A-Z0-9]{5})(?![A-Z0-9])", text))
    for _, value in parts:
        states.update(re.findall(r"^\[([A-Z0-9]{5})\]", value))
    states.update(value for name, value in parts
                  if name in ("sqlstate", "sql_state", "argument") and re.fullmatch(r"[A-Z0-9]{5}", value))
    codes = set(re.findall(r"(?:NativeError|ErrorCode|native error)\s*[=:]\s*(\d{1,8})(?!\d)",
                           text, re.IGNORECASE))
    codes.update(re.findall(r"\((\d{1,8})\)\s*\(SQL[A-Za-z0-9_]+\)", text))
    codes.update(value for name, value in parts
                 if name in ("native_error", "native_code") and re.fullmatch(r"\d{1,8}", value))
    kind = type(error).__name__
    return {
        "provider_error_type": kind if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", kind) else "Exception",
        "sql_states": sorted(states)[:8], "native_codes": sorted(codes)[:8],
        "categories": [name for name, phrases in categories.items() if any(p in lowered for p in phrases)],
    }


def log_sql_failure(error, operation):
    operation = operation if operation in ("connect", "transaction", "rollback", "close", "runtime") else "runtime"
    LOGGER.warning("watch_sql_failure %s", canonical({
        "operation": operation, **sql_failure_metadata(error),
    }).decode("utf-8"), exc_info=False)
