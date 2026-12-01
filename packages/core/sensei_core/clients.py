"""Real model clients implementing the ModelClient protocol (router.py).

Standard library only. FakeClient lives in router.py.
"""

from __future__ import annotations

import json
import os
import socket
import urllib.error
import urllib.request
from typing import Any, Callable

from sensei_core.config import Route
from sensei_core.credentials import ANTHROPIC_KEY_SERVICE, KIMI_KEY_SERVICE, keychain_secret
from sensei_core.egress import OLLAMA_URL_ENV, EgressBlocked, EgressGuard, EgressPolicy, network_transport

OLLAMA_BASE_URL = "http://localhost:11434"
# Slice 35: Moonshot's OpenAI-compatible API, as documented at build time (see CHANGELOG).
KIMI_BASE_URL = "https://api.moonshot.ai/v1"
KIMI_CHAT_PATH = "/chat/completions"


def ollama_base_url(environ: dict[str, str] | None = None) -> str:
    """This machine's Ollama, unless SENSEI_OLLAMA_URL names another (a container's host, #46; egress.toml must
    recognise it, or the egress policy refuses to load)."""
    env = os.environ if environ is None else environ
    return env.get(OLLAMA_URL_ENV, "").strip() or OLLAMA_BASE_URL


class OllamaUnavailable(RuntimeError):
    """Raised when the Ollama server cannot serve a completion."""


def _post_json(url: str, body: dict[str, Any], timeout: float, opener: Callable[..., Any]) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with opener(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class OllamaClient:
    """Calls a local Ollama server's /api/generate endpoint.

    Through the egress guard (#42) as backend "ollama", which egress.toml lists on loopback only: a base_url
    pointed off the machine is refused before LOCAL_ONLY content could leave it.
    """

    def __init__(
        self,
        model: str,
        base_url: str | None = None,
        timeout: float = 120.0,
        think: bool | None = None,
        *,
        opener: Callable[..., Any] = network_transport,
        egress_policy: EgressPolicy | None = None,
    ) -> None:
        self.model = model
        self.url = (base_url or ollama_base_url()).rstrip("/") + "/api/generate"
        self.timeout = timeout
        self.think = think  # None: leave the field out and use the server default
        self.egress_guard = EgressGuard("ollama", policy=egress_policy, transport=opener)

    @classmethod
    def for_route(cls, route: Route, **kwargs: Any) -> "OllamaClient":
        """Build a client from route config (model and think), per Principle 1."""
        return cls(route.model, think=route.think, **kwargs)

    def request_body(self, prompt: str) -> dict[str, Any]:
        body: dict[str, Any] = {"model": self.model, "prompt": prompt, "stream": False}
        if self.think is not None:
            body["think"] = self.think
        return body

    def complete(self, prompt: str) -> str:
        body = self.request_body(prompt)
        try:
            data = _post_json(self.url, body, self.timeout, self.egress_guard)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace").strip()
            raise OllamaUnavailable(
                f"Ollama returned HTTP {e.code} for model {self.model!r}: {detail}"
            ) from e
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            reason = getattr(e, "reason", e)
            raise OllamaUnavailable(f"cannot reach Ollama at {self.url}: {reason}") from e

        if "error" in data:
            raise OllamaUnavailable(f"Ollama error for model {self.model!r}: {data['error']}")
        response = data.get("response")
        if not isinstance(response, str):
            raise OllamaUnavailable(f"Ollama reply for model {self.model!r} had no 'response' text")
        return response


class KimiUnavailable(RuntimeError):
    """The Kimi route cannot serve a completion. error_class names why (traced in route_failure)."""

    fail_closed = False  # a route failure: the Executor's retry and escalation rules apply

    def __init__(self, message: str, error_class: str) -> None:
        super().__init__(message)
        self.error_class = error_class


class KimiKeyMissing(KimiUnavailable):
    """No Kimi key in the Keychain: the route is unavailable, and the run stops (never re-routed)."""

    fail_closed = True

    def __init__(self, where: str | None = None) -> None:
        if where is None:  # the default source: the Keychain
            super().__init__(f"Kimi API key not found in the macOS Keychain (service {KIMI_KEY_SERVICE!r}, "
                             "account 'sensei'); the cheap_api route is unavailable. Add it with: security "
                             f"add-generic-password -a sensei -s {KIMI_KEY_SERVICE} -U -w", "key_absent")
        else:  # #50: the source actually configured (a container reads KIMI_API_KEY from its environment)
            super().__init__(f"Kimi API key not found in {where}; the cheap_api route is unavailable", "key_absent")


class KimiQuotaExhausted(KimiUnavailable):
    """HTTP 429 exceeded_current_quota_error: the account has no balance. A state, not a burst.

    Retrying cannot succeed until the owner tops up, so the run stops (Slice 36). Any other 429
    is a rate limit, transient, and keeps the retry-then-escalate rules.
    """

    fail_closed = True

    def __init__(self, model: str) -> None:
        super().__init__(f"Kimi returned HTTP 429 for model {model!r} (exceeded_current_quota_error): the "
                         "Moonshot account's quota or balance is exhausted; the cheap_api route is unavailable "
                         "until it is topped up", "quota_exhausted")


QUOTA_EXHAUSTED = "exceeded_current_quota_error"


def _http_error_class(status: int) -> str:
    if status in (401, 403):
        return "auth_failed"
    if status == 429:
        return "rate_limited"
    if status >= 500:
        return "server_error"
    return "bad_request"


class KimiClient:
    """Calls Moonshot's chat-completions endpoint for one route. Standard library only.

    The key is fetched from the credential broker on every call and held only for
    that request. It never appears in an error message, so it cannot reach a trace
    (route_failure, run_escalated), the egress log, or a gateway response.

    Every request goes through the egress guard (#42) as backend "kimi": `opener` is the transport under it
    (the network by default; tests pass a fake), and a base_url egress.toml doesn't list is refused.
    """

    destination_host = "api.moonshot.ai"  # the egress log's host (Slice 23)

    def __init__(
        self,
        model: str,
        *,
        base_url: str = KIMI_BASE_URL,
        timeout: float = 120.0,
        max_completion_tokens: int = 4096,
        reasoning_effort: str | None = "low",
        key: Callable[[], str | None] = lambda: keychain_secret(KIMI_KEY_SERVICE),
        opener: Callable[..., Any] = network_transport,
        egress_policy: EgressPolicy | None = None,
        key_where: str | None = None,
    ) -> None:
        self.model = model
        self.url = base_url.rstrip("/") + KIMI_CHAT_PATH
        self._key_where = key_where  # where a missing key should have been, for the error (None: the Keychain)
        self.timeout = timeout
        self.max_completion_tokens = max_completion_tokens  # bounds one call's output, so its cost
        self.reasoning_effort = reasoning_effort  # K3 always thinks; None leaves the server default
        self._key = key
        self.egress_guard = EgressGuard("kimi", policy=egress_policy, transport=opener)
        self._open = self.egress_guard

    @classmethod
    def for_route(cls, route: Route, **kwargs: Any) -> "KimiClient":
        return cls(route.model, **kwargs)

    def request_body(self, prompt: str) -> dict[str, Any]:
        # temperature, top_p and n are fixed by Moonshot for K3-series models; they are left out.
        body: dict[str, Any] = {"model": self.model, "messages": [{"role": "user", "content": prompt}],
                                "stream": False, "max_completion_tokens": self.max_completion_tokens}
        if self.reasoning_effort is not None:
            body["reasoning_effort"] = self.reasoning_effort
        return body

    def complete(self, prompt: str) -> str:
        key = self._key()
        if not key:
            raise KimiKeyMissing(self._key_where)
        request = urllib.request.Request(
            self.url,
            data=json.dumps(self.request_body(prompt)).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
            method="POST",
        )
        try:
            with self._open(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as e:
            # Only the status and Moonshot's error type reach the message: never the body
            # verbatim (it could echo the request), never the key.
            kind = _error_type(e)
            if e.code == 429 and kind == QUOTA_EXHAUSTED:
                raise KimiQuotaExhausted(self.model) from None
            shown = f" ({kind})" if kind else ""
            raise KimiUnavailable(f"Kimi returned HTTP {e.code} for model {self.model!r}{shown}",
                                  _http_error_class(e.code)) from None
        except (TimeoutError, socket.timeout) as e:
            raise KimiUnavailable(f"Kimi call timed out after {self.timeout:g} s", "timeout") from e
        except (urllib.error.URLError, ConnectionError, OSError) as e:
            reason = getattr(e, "reason", e)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                raise KimiUnavailable(f"Kimi call timed out after {self.timeout:g} s", "timeout") from None
            raise KimiUnavailable(f"cannot reach Kimi at {self.destination_host}: {type(reason).__name__}",
                                  "unreachable") from None
        try:
            content = json.loads(raw.decode("utf-8"))["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            content = None
        if not isinstance(content, str) or not content:
            raise KimiUnavailable(f"Kimi reply for model {self.model!r} had no message content", "bad_response")
        return content


def _error_type(e: urllib.error.HTTPError) -> str:
    """Moonshot's error.type, if it is a plain identifier; never the message (it can echo input)."""
    try:
        err = json.loads(e.read().decode("utf-8")).get("error", {})
        kind = err.get("type") if isinstance(err, dict) else None
    except (ValueError, AttributeError, OSError):
        kind = None
    return kind if isinstance(kind, str) and kind.replace("_", "").isalnum() else ""


def list_ollama_models(base_url: str | None = None, timeout: float = 5.0) -> list[str]:
    """Return the names of locally pulled models; raise OllamaUnavailable if unreachable."""
    base_url = base_url or ollama_base_url()
    try:
        with EgressGuard("ollama")(base_url.rstrip("/") + "/api/tags", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
        reason = getattr(e, "reason", e)
        raise OllamaUnavailable(f"cannot reach Ollama at {base_url}: {reason}") from e
    return [m["name"] for m in data.get("models", []) if "name" in m]


def choose_local_model(requested: str | None, configured: str) -> tuple[str, str | None]:
    """Pick a pulled Ollama model: requested, else configured, else any Qwen, else the first.

    Returns (model, note); note explains a fallback. Raises OllamaUnavailable
    saying exactly what is missing.
    """
    import shutil

    if shutil.which("ollama") is None:
        raise OllamaUnavailable("Ollama is not installed: install it from https://ollama.com, then run `ollama serve`.")
    try:
        pulled = list_ollama_models()
    except OllamaUnavailable as e:
        raise OllamaUnavailable(f"Ollama server is not running ({e}). Start it with `ollama serve` or the Ollama app.") from None
    if not pulled:
        raise OllamaUnavailable("Ollama is running but no model is pulled (`ollama list` is empty). Try `ollama pull qwen3`.")
    if requested:
        if requested not in pulled:
            raise OllamaUnavailable(f"Model {requested!r} is not pulled. Pulled models: {', '.join(pulled)}")
        return requested, None
    if configured in pulled:
        return configured, None
    for name in pulled:
        if name.startswith("qwen"):
            return name, None
    return pulled[0], (
        f"configured model {configured!r} and no Qwen model are pulled; "
        f"using {pulled[0]!r}. Pulled: {', '.join(pulled)}"
    )


# ---- SenseiBench Slice 2 (#30): the Claude reference backend ----

# First-party API list prices, USD per million tokens (input, output). Thinking tokens bill as output.
ANTHROPIC_USD_PER_MTOK = {"claude-sonnet-5-5": (2.00, 10.00)}


class AnthropicUnavailable(RuntimeError):
    """The Anthropic route cannot serve a completion. error_class names why; never carries the key."""

    fail_closed = False  # a route failure: the Executor's retry rules apply

    def __init__(self, message: str, error_class: str) -> None:
        super().__init__(message)
        self.error_class = error_class


class AnthropicKeyMissing(AnthropicUnavailable):
    """No Anthropic key in the Keychain: the run stops (never re-routed, never retried)."""

    fail_closed = True

    def __init__(self) -> None:
        super().__init__(f"Anthropic API key not found in the macOS Keychain (service {ANTHROPIC_KEY_SERVICE!r}, "
                         "account 'sensei')", "key_absent")


class AnthropicClient:
    """Calls the Claude Messages API through the official `anthropic` SDK (an optional dependency: core[anthropic]).

    Like KimiClient, the key is read from the credential broker for each call and never kept, logged or put in an
    error. The SDK's own retries are off (max_retries=0) so every retry is the Executor's, and traced. Each call's
    actual usage (input and output tokens, thinking included) is added to `usage` and priced into `cost_usd`, so a
    spend cap can be enforced on real spend, not an estimate. A refusal is a failure, never a silent fallback to
    another model: the reference measures this model only.

    The SDK's HTTP layer runs over the egress guard (#42) as backend "anthropic": every request, and every
    redirect hop, is checked before it is sent, so a base URL egress.toml doesn't list (ANTHROPIC_BASE_URL, say)
    is refused with EgressBlocked rather than reported as a connection error.
    """

    destination_host = "api.anthropic.com"

    def __init__(self, model: str, *, max_tokens: int = 16000, effort: str | None = None, timeout: float = 300.0,
                 key: Callable[[], str | None] = lambda: keychain_secret(ANTHROPIC_KEY_SERVICE),
                 sdk_client: Any = None, transport: Any = None, egress_policy: EgressPolicy | None = None) -> None:
        self.model = model
        self.max_tokens = max_tokens
        self.effort = effort  # None: the model's default effort
        self.timeout = timeout
        self._key = key
        self._sdk = sdk_client  # tests inject a fake with .messages.create
        self._transport = transport  # the httpx transport under the guard; None: the network (tests pass a fake)
        self.egress_guard = EgressGuard("anthropic", policy=egress_policy)
        self.usage = {"input_tokens": 0, "output_tokens": 0}
        self.calls = 0
        self.cost_usd = 0.0
        self.price = ANTHROPIC_USD_PER_MTOK.get(model)

    def request(self, prompt: str) -> dict[str, Any]:
        body: dict[str, Any] = {"model": self.model, "max_tokens": self.max_tokens,
                                "messages": [{"role": "user", "content": prompt}]}
        if self.effort is not None:
            body["output_config"] = {"effort": self.effort}
        return body

    def complete(self, prompt: str) -> str:
        key = self._key()
        if not key:
            raise AnthropicKeyMissing()
        import anthropic  # optional: only a run that selects this backend needs it

        http = None
        if self._sdk is None:  # the SDK's own HTTP client and defaults (redirects followed), over the guard
            http = anthropic.DefaultHttpxClient(transport=self.egress_guard.httpx_transport(self._transport))
        client = self._sdk or anthropic.Anthropic(api_key=key, max_retries=0, timeout=self.timeout, http_client=http)
        del key
        try:
            response = client.messages.create(**self.request(prompt))
        except anthropic.APITimeoutError:
            raise AnthropicUnavailable(f"Anthropic call timed out after {self.timeout:g} s", "timeout") from None
        except anthropic.APIConnectionError as e:
            if isinstance(e.__cause__, EgressBlocked):
                raise e.__cause__ from None  # refused before sending: fail closed, not "unreachable"
            raise AnthropicUnavailable(f"cannot reach Anthropic at {self.destination_host}: {type(e).__name__}",
                                       "unreachable") from None
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
            raise AnthropicUnavailable(f"Anthropic returned HTTP {e.status_code} for model {self.model!r}",
                                       "auth_failed") from None
        except anthropic.RateLimitError:
            raise AnthropicUnavailable(f"Anthropic returned HTTP 429 for model {self.model!r}", "rate_limited") from None
        except anthropic.APIStatusError as e:
            kind = "server_error" if e.status_code >= 500 else "bad_request"
            raise AnthropicUnavailable(f"Anthropic returned HTTP {e.status_code} for model {self.model!r}", kind) from None
        finally:
            if http is not None:
                http.close()
        self.calls += 1
        usage = getattr(response, "usage", None)
        tokens_in = int(getattr(usage, "input_tokens", 0) or 0)
        tokens_out = int(getattr(usage, "output_tokens", 0) or 0)
        self.usage["input_tokens"] += tokens_in
        self.usage["output_tokens"] += tokens_out
        if self.price is not None:
            self.cost_usd += tokens_in / 1e6 * self.price[0] + tokens_out / 1e6 * self.price[1]
        if getattr(response, "stop_reason", None) == "refusal":
            raise AnthropicUnavailable(f"Anthropic model {self.model!r} declined the request (refusal)", "refusal")
        text = "".join(getattr(b, "text", "") for b in getattr(response, "content", []) if getattr(b, "type", "") == "text")
        if not text:
            raise AnthropicUnavailable(f"Anthropic reply for model {self.model!r} had no text", "bad_response")
        return text

