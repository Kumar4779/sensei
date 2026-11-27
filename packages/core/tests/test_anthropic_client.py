"""SenseiBench Slice 2 (#30): the Claude reference backend, offline. A fake SDK client stands in for the API."""

import socket
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from sensei_core.clients import AnthropicClient, AnthropicKeyMissing, AnthropicUnavailable

KEY = "sk-ant-TEST-not-a-real-key-0000"
REQ = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test tried to open a network connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)


class FakeSDK:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []
        self.messages = self

    def create(self, **body):
        self.requests.append(body)
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def reply(text="A structured summary.", tokens_in=1000, tokens_out=500, stop="end_turn"):
    blocks = [SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)] if text else []
    return SimpleNamespace(content=blocks, stop_reason=stop,
                           usage=SimpleNamespace(input_tokens=tokens_in, output_tokens=tokens_out))


def client(*replies, **kw):
    sdk = FakeSDK(*replies)
    return AnthropicClient("claude-sonnet-5-5", key=lambda: KEY, sdk_client=sdk, **kw), sdk


def test_it_sends_the_prompt_and_returns_only_the_text():
    c, sdk = client(reply())
    assert c.complete("Summarise this.") == "A structured summary."
    assert sdk.requests == [{"model": "claude-sonnet-5-5", "max_tokens": 16000,
                             "messages": [{"role": "user", "content": "Summarise this."}]}]


def test_actual_usage_is_priced_from_the_api_counts():
    c, _ = client(reply(tokens_in=1000, tokens_out=500), reply(tokens_in=2000, tokens_out=1000))
    c.complete("a")
    c.complete("b")
    assert c.usage == {"input_tokens": 3000, "output_tokens": 1500} and c.calls == 2
    assert c.cost_usd == pytest.approx(3000 / 1e6 * 2.00 + 1500 / 1e6 * 10.00)  # Sonnet 5.5: $2 / $10 per MTok


def test_effort_is_sent_only_when_set():
    c, sdk = client(reply(), effort="low")
    c.complete("a")
    assert sdk.requests[0]["output_config"] == {"effort": "low"}


def test_a_refusal_is_a_failure_not_a_fallback_and_still_costs():
    c, _ = client(reply(text="", stop="refusal", tokens_in=100, tokens_out=0))
    with pytest.raises(AnthropicUnavailable) as e:
        c.complete("a")
    assert e.value.error_class == "refusal" and c.usage["input_tokens"] == 100


def test_an_empty_reply_is_a_bad_response():
    c, _ = client(reply(text=""))
    with pytest.raises(AnthropicUnavailable) as e:
        c.complete("a")
    assert e.value.error_class == "bad_response"


def test_a_missing_key_fails_closed_before_any_call():
    sdk = FakeSDK()
    c = AnthropicClient("claude-sonnet-5-5", key=lambda: None, sdk_client=sdk)
    with pytest.raises(AnthropicKeyMissing) as e:
        c.complete("a")
    assert e.value.fail_closed and e.value.error_class == "key_absent" and sdk.requests == []


def status(cls, code):
    return cls(f"error {KEY}", response=httpx2.Response(code, request=REQ), body={"key": KEY})


@pytest.mark.parametrize("error, error_class", [
    (anthropic.APITimeoutError(request=REQ), "timeout"),
    (anthropic.APIConnectionError(request=REQ), "unreachable"),
    (status(anthropic.AuthenticationError, 401), "auth_failed"),
    (status(anthropic.PermissionDeniedError, 403), "auth_failed"),
    (status(anthropic.RateLimitError, 429), "rate_limited"),
    (status(anthropic.InternalServerError, 529), "server_error"),
    (status(anthropic.BadRequestError, 400), "bad_request")])
def test_api_errors_are_classified_and_never_carry_the_key(error, error_class):
    c, _ = client(error)
    with pytest.raises(AnthropicUnavailable) as e:
        c.complete("a")
    assert e.value.error_class == error_class and KEY not in str(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__  # the SDK error (with its body) is dropped
    assert not e.value.fail_closed  # route failures: the Executor's retry rule applies, and is traced


def test_the_sdk_never_retries_on_its_own(monkeypatch):
    made = []

    class SpySDK(FakeSDK):
        def __init__(self, **kw):
            made.append(kw)
            super().__init__(reply())
    monkeypatch.setattr(anthropic, "Anthropic", SpySDK)
    AnthropicClient("claude-sonnet-5-5", key=lambda: KEY).complete("a")
    assert made[0]["max_retries"] == 0 and made[0]["api_key"] == KEY
