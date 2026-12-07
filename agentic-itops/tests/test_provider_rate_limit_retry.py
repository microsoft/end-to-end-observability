"""Card M-02 C10: an HTTP 429 from responses.create is sent again inside the same transport call.

Offline only: a scripted client or the real SDK over httpx.MockTransport, with an injected clock and sleep.
"""
import logging
from types import SimpleNamespace

import pytest

from agentic_itops.consumer import responses
from agentic_itops.consumer.contracts import strict_json
from agentic_itops.consumer.responses import OpenAIResponsesTransport, RuntimeAgent
from tests import test_consumer_responses as consumer
from tests.test_consumer_responses import SCHEMA, message

AGENT = RuntimeAgent.create("ops-orchestrator", "7", SCHEMA, {}, {"portfolio_sha256": "a" * 64})
HISTORY = [{"type": "message", "role": "user", "content": "private-history-marker"}]


class StatusError(Exception):
    def __init__(self, status_code, headers=None):
        super().__init__(f"synthetic provider status {status_code}")
        self.status_code = status_code
        self.response = SimpleNamespace(headers={} if headers is None else headers)


class BareRateLimit(Exception):
    status_code = 429


class FakeTime:
    def __init__(self):
        self.now, self.slept = 100.0, []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class Client:
    """Records every send (options and fields) and answers from a script; each send takes send_seconds."""

    def __init__(self, script, time, send_seconds=0.0):
        self.script, self.time, self.send_seconds, self.sends = list(script), time, send_seconds, []

    def with_options(self, **options):
        return SimpleNamespace(responses=SimpleNamespace(create=lambda **fields: self.create(options, fields)))

    def create(self, options, fields):
        self.sends.append((options, fields))
        self.time.now += self.send_seconds
        outcome = self.script.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return SimpleNamespace(model_dump=lambda **kwargs: outcome)


def respond(script, *, timeout=240.0, send_seconds=0.0, time=None, **options):
    time = time or FakeTime()
    client = Client(script, time, send_seconds)
    transport = OpenAIResponsesTransport(client, sleep=time.sleep, clock=time.clock, **options)
    try:
        return transport.respond(AGENT, HISTORY, 100, timeout), client, time
    except Exception as error:
        error.client, error.time = client, time
        raise


def test_constants_are_named_once():
    assert (responses.RATE_LIMIT_RETRIES, responses.RATE_LIMIT_WAIT_DEFAULT,
            responses.RATE_LIMIT_WAIT_FLOOR, responses.RATE_LIMIT_WAIT_CAP) == (2, 20.0, 5.0, 60.0)


def test_a_429_then_success_returns_the_response_after_one_wait_of_retry_after():
    result, client, time = respond([StatusError(429, {"retry-after": "7"}), message()], send_seconds=1.2)
    assert result == message()
    assert time.slept == [7.0] and len(client.sends) == 2


@pytest.mark.parametrize("error", [
    StatusError(429), StatusError(429, {"retry-after": ""}), StatusError(429, {"retry-after": "soon"}),
    StatusError(429, {"retry-after": "Wed, 02 Dec 2026 07:28:00 GMT"}), StatusError(429, {"retry-after": "nan"}),
    StatusError(429, {"retry-after": "inf"}), BareRateLimit("no response attached"),
])
def test_a_missing_or_non_numeric_retry_after_waits_the_default(error):
    _, _, time = respond([error, message()])
    assert time.slept == [20.0]


@pytest.mark.parametrize("value,wait", [
    ("0", 5.0), ("1", 5.0), ("-3", 5.0), ("4.9", 5.0), ("5", 5.0), ("12.5", 12.5), ("60", 60.0), ("61", 60.0),
    ("3600", 60.0),
])
def test_the_wait_is_never_under_the_floor_or_over_the_cap(value, wait):
    _, _, time = respond([StatusError(429, {"retry-after": value}), message()])
    assert time.slept == [wait]


def test_two_429s_then_success():
    result, client, time = respond([StatusError(429, {"retry-after": "7"}), StatusError(429, {"retry-after": "9"}),
                                    message()])
    assert result == message()
    assert time.slept == [7.0, 9.0] and len(client.sends) == 3


def test_three_429s_raise_the_third():
    errors = [StatusError(429, {"retry-after": "7"}) for _ in range(3)]
    with pytest.raises(StatusError) as caught:
        respond([*errors, message()])
    assert caught.value is errors[2]
    assert caught.value.time.slept == [7.0, 7.0] and len(caught.value.client.sends) == 3


@pytest.mark.parametrize("timeout,send_seconds,retry_after", [
    (24.0, 0.0, "20"), (30.0, 1.2, "25"), (9.9, 0.0, "5"), (64.9, 0.0, "3600"), (4.0, 0.0, "0"),
])
def test_a_wait_that_would_leave_under_five_seconds_is_not_started(timeout, send_seconds, retry_after):
    error = StatusError(429, {"retry-after": retry_after})
    with pytest.raises(StatusError) as caught:
        respond([error, message()], timeout=timeout, send_seconds=send_seconds)
    assert caught.value is error
    assert caught.value.time.slept == [] and len(caught.value.client.sends) == 1


def test_a_wait_that_leaves_exactly_five_seconds_is_taken():
    _, client, time = respond([StatusError(429, {"retry-after": "20"}), message()], timeout=25.0)
    assert time.slept == [20.0]
    assert [options["timeout"] for options, _ in client.sends] == [25.0, 5.0]


class OverrunTime(FakeTime):
    """A sleep that advances the clock by more than it was asked to (a stalled process)."""

    def __init__(self, overrun):
        super().__init__()
        self.overrun = overrun

    def sleep(self, seconds):
        super().sleep(seconds)
        self.now += self.overrun


@pytest.mark.parametrize("overrun", [0.01, 5.1, 6.0, 30.0, 600.0])
def test_a_wait_that_overruns_into_the_last_five_seconds_raises_the_429_without_sending(overrun):
    error = StatusError(429, {"retry-after": "20"})
    with pytest.raises(StatusError) as caught:
        respond([error, message()], timeout=25.0, time=OverrunTime(overrun))
    assert caught.value is error
    assert caught.value.time.slept == [20.0] and len(caught.value.client.sends) == 1


@pytest.mark.parametrize("overrun,left", [(0.5, 9.5), (5.0, 5.0)])
def test_a_wait_that_overruns_but_leaves_the_floor_still_sends(overrun, left):
    result, client, time = respond([StatusError(429, {"retry-after": "20"}), message()], timeout=30.0,
                                   time=OverrunTime(overrun))
    assert result == message() and time.slept == [20.0]
    assert [options["timeout"] for options, _ in client.sends] == [30.0, left]


def test_each_send_gets_the_time_that_is_left():
    _, client, time = respond([StatusError(429, {"retry-after": "7"}), StatusError(429, {"retry-after": "11"}),
                               message()], send_seconds=1.5)
    assert [options["timeout"] for options, _ in client.sends] == [240.0, 240.0 - 8.5, 240.0 - 21.0]
    assert all(options["max_retries"] == 0 for options, _ in client.sends)


@pytest.mark.parametrize("error", [
    StatusError(500, {"retry-after": "7"}), StatusError(503, {"retry-after": "7"}), StatusError(408),
    StatusError("429", {"retry-after": "7"}), StatusError(None), TimeoutError("ambiguous provider attempt"),
    ConnectionError("connection reset"),
])
def test_every_other_error_is_raised_at_once(error):
    with pytest.raises(type(error)) as caught:
        respond([error, message()])
    assert caught.value is error
    assert caught.value.time.slept == [] and len(caught.value.client.sends) == 1


def test_the_request_sent_again_is_identical_and_the_final_response_policy_runs_once():
    decided = []
    _, client, _ = respond([StatusError(429, {"retry-after": "7"}), StatusError(429), message()],
                           final_response_required=lambda: decided.append(True) or True)
    assert decided == [True]
    first = client.sends[0][1]
    assert all(fields == first for _, fields in client.sends)
    assert set(first) == {"input", "store", "parallel_tool_calls", "truncation", "max_output_tokens", "extra_body",
                          "tool_choice"}
    assert first["input"] is HISTORY


def test_each_wait_logs_one_warning_line_without_request_content(caplog):
    with caplog.at_level(logging.WARNING, logger=responses.__name__):
        respond([StatusError(429, {"retry-after": "7"}), StatusError(429, {"retry-after": "9"}), message()])
    lines = [record.getMessage() for record in caplog.records if record.name == responses.__name__]
    assert lines == ["provider_rate_limited attempt=1 wait_seconds=7.0",
                     "provider_rate_limited attempt=2 wait_seconds=9.0"]
    assert not any("private-history-marker" in record.getMessage() for record in caplog.records)


def rate_limited_then_completed(bodies):
    import httpx

    def receive(request):
        bodies.append(strict_json(request.content))
        if len(bodies) == 1:
            return httpx.Response(429, headers={"retry-after": "7"},
                                  json={"error": {"code": "rate_limit_exceeded", "message": "synthetic"}})
        return httpx.Response(200, json=message())
    return httpx.Client(transport=httpx.MockTransport(receive))


def test_real_sdk_rate_limit_error_is_sent_again_after_its_retry_after():
    openai = pytest.importorskip("openai", reason="install requirements-foundry.txt")
    bodies, time = [], FakeTime()
    with rate_limited_then_completed(bodies) as http:
        with openai.OpenAI(api_key="unit-test-placeholder", base_url="https://example.invalid",
                           http_client=http) as client:
            result = OpenAIResponsesTransport(client, sleep=time.sleep, clock=time.clock).respond(
                AGENT, HISTORY, 100, 240.0)
    assert result["status"] == "completed"
    assert time.slept == [7.0]
    assert len(bodies) == 2 and bodies[0] == bodies[1]


def test_engine_ledger_and_events_see_one_call_for_a_request_sent_again(tmp_path):
    openai = pytest.importorskip("openai", reason="install requirements-foundry.txt")
    kinds, bodies, time = [], [], FakeTime()
    engine, _, factory = consumer.setup(tmp_path, [], event_sink=lambda kind, event: kinds.append(kind))
    with rate_limited_then_completed(bodies) as http:
        with openai.OpenAI(api_key="unit-test-placeholder", base_url="https://example.invalid",
                           http_client=http) as client:
            engine.transport = OpenAIResponsesTransport(client, sleep=time.sleep, clock=time.clock)
            assert engine.invoke("ops-orchestrator", {})["summary"]
    assert len(bodies) == 2 and time.slept == [7.0]
    assert kinds.count("invocation_intent") == 1 and kinds.count("provider_returned") == 1
    with factory() as connection:
        assert connection.execute(
            "SELECT state, COUNT(*) FROM itops_runtime_call GROUP BY state").fetchall() == [("settled", 1)]
