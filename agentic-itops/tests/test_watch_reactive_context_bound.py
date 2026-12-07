from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentic_itops.consumer.contracts import ContractError
from agentic_itops.watch_reactive.executor import JournalTransport


def _transport():
    agent = SimpleNamespace(reference=SimpleNamespace(name="rca-investigator", extra_body=lambda: {}))
    inner = Mock()
    inner.respond.return_value = {"ok": True}
    store = Mock()
    transport = JournalTransport(inner, store, Mock(), {"investigation_id": "x"}, lambda: 60,
                                 input_bound=131072, definitions={"rca-investigator": {"d": "x" * 1000}})
    return transport, agent, inner


def test_context_bound_estimates_tokens_from_bytes():
    transport, agent, inner = _transport()
    history = [{"type": "message", "role": "user", "content": "a" * 200_000}]
    assert transport.respond(agent, history, 8192, 30) == {"ok": True}
    inner.respond.assert_called_once()


def test_context_bound_still_rejects_oversized_context():
    transport, agent, inner = _transport()
    history = [{"type": "message", "role": "user", "content": "a" * 400_000}]
    with pytest.raises(ContractError, match="complete_context_exceeds"):
        transport.respond(agent, history, 8192, 30)
    inner.respond.assert_not_called()
