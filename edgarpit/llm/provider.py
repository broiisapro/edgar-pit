"""Chat Completions-compatible LLM provider with recorded, record and live modes (decision A-46).

The provider contract is frozen here and implemented in this module. A request
is identified by its messages, temperature and extractor version (the model id
is deliberately excluded), hashed to a 12-hex-character key under
``<accession>__<request-sha12>``. Recorded mode answers only from the ``llm``
raw-cache endpoint and fails with :class:`MissingRecordingError` when the key is
absent; record and live modes call ``{LLM_BASE_URL}/chat/completions`` and store
only the assistant content, finish reason and token counts (never the model
name, headers or key).
"""

from __future__ import annotations

import hashlib
import json
import random
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from tenacity import RetryCallState, Retrying, retry_if_exception_type, stop_after_attempt

from edgarpit.config import Settings
from edgarpit.rawcache import RawCache
from edgarpit.sec_client import (
    MAX_ATTEMPTS,
    MAX_BACKOFF_SECONDS,
    MAX_RETRY_AFTER_SECONDS,
    _parse_retry_after,
    llm_url,
)

ProviderMode = Literal["recorded", "record", "live"]

#: Raw-cache endpoint that stores recorded provider responses (decision A-46).
LLM_CACHE_ENDPOINT = "llm"

#: Default request-rate ceiling: at most one provider request per second.
LLM_MAX_REQUESTS_PER_SECOND = 1.0

#: HTTP 429 responses allowed in one request before the allowance is treated as
#: used up: one short retry, then :class:`LLMAllowanceExhaustedError`.
LLM_ALLOWANCE_ATTEMPTS = 2

#: Longest wait in seconds before that one retry after HTTP 429.
LLM_ALLOWANCE_MAX_WAIT_SECONDS = 5.0

# Extra spacing so float rounding can never let one extra request into a
# rolling one-second window (the same guard the SEC client uses).
_RATE_EPSILON_SECONDS = 1e-6

# JSON colon/comma separators with sorted keys make the hashed request bytes
# canonical and independent of dict insertion order.
_CANONICAL_SEPARATORS = (",", ":")


@dataclass(frozen=True)
class Message:
    """One chat message: ``role`` (``system``, ``user`` or ``assistant``) and ``content``."""

    role: str
    content: str


@dataclass(frozen=True)
class LLMResponse:
    """A provider response stored in the raw cache and returned by ``complete``.

    ``content`` is the assistant message text, ``finish_reason`` the API's stop
    reason (for example ``stop`` or ``length``), and ``prompt_tokens`` and
    ``completion_tokens`` the token counts reported by the API. No model name or
    request header is kept.
    """

    content: str
    finish_reason: str
    prompt_tokens: int
    completion_tokens: int


def _canonical_json(payload: Mapping[str, Any]) -> bytes:
    """Return ``payload`` as canonical UTF-8 JSON bytes (sorted keys, compact)."""
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=_CANONICAL_SEPARATORS,
    ).encode("utf-8")


def _message_payloads(messages: Sequence[Message]) -> list[dict[str, str]]:
    """Return the role/content dicts of ``messages`` in conversation order."""
    return [{"role": message.role, "content": message.content} for message in messages]


def request_key(
    messages: Sequence[Message],
    *,
    accession: str,
    extractor_version: str,
    temperature: float = 0.0,
) -> str:
    """Return the raw-cache key ``<accession>__<request-sha12>`` for one request.

    ``messages`` is the chat prompt in order (each a :class:`Message` with its
    ``role`` and ``content``), ``accession`` the filing's
    ``NNNNNNNNNN-YY-NNNNNN`` number and ``extractor_version`` the prompt or
    pattern-set version (for example ``prompt-v1``). ``temperature`` is the
    sampling temperature (default ``0.0``). The hash is the first 12 lowercase
    hexadecimal characters of the SHA-256 of the canonical request JSON (sorted
    keys, compact separators) covering the messages, temperature and extractor
    version, but never the model id, so the same request maps to the same
    cached response whatever model id is configured. Raises ``ValueError`` for
    an empty accession or extractor version.
    """
    if not accession:
        raise ValueError("accession must not be empty")
    if not extractor_version:
        raise ValueError("extractor_version must not be empty")
    normalized_temperature = 0.0 if float(temperature) == 0.0 else float(temperature)
    payload = {
        "extractor_version": extractor_version,
        "messages": _message_payloads(messages),
        "temperature": normalized_temperature,
    }
    digest = hashlib.sha256(_canonical_json(payload)).hexdigest()[:12]
    return f"{accession}__{digest}"


class LLMProviderError(Exception):
    """Base class for LLM provider failures.

    Missing or malformed live settings name the variable without its value, and
    transport, HTTP or response-shape failures are reported through this class.
    """


class MissingRecordingError(LLMProviderError):
    """Recorded mode has no cached response for the request key."""


class LLMAllowanceExhaustedError(LLMProviderError):
    """The endpoint's usage allowance is used up: HTTP 429 persisted after one short retry."""


class _RetryableStatus(Exception):
    """HTTP 429/5xx response that tenacity may retry."""

    def __init__(self, status: int, retry_after: float | None) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.retry_after = retry_after


class _IntervalLimiter:
    """Minimum spacing between request starts, enforcing at most ``rate`` req/s."""

    def __init__(self, rate: float = LLM_MAX_REQUESTS_PER_SECOND) -> None:
        if rate <= 0:
            raise ValueError("rate must be positive")
        self._spacing = 1.0 / rate + _RATE_EPSILON_SECONDS
        self._next_at = 0.0

    def wait(self) -> None:
        """Sleep until the next request may start, then reserve its slot."""
        now = time.monotonic()
        if now < self._next_at:
            time.sleep(self._next_at - now)
            now = time.monotonic()
        self._next_at = max(now, self._next_at) + self._spacing


def _retry_wait(state: RetryCallState) -> float:
    """Wait before the next attempt: ``Retry-After`` or jittered exponential backoff.

    HTTP 429 waits are capped at :data:`LLM_ALLOWANCE_MAX_WAIT_SECONDS` because
    only one short retry is made before the allowance is reported as exhausted.
    """
    outcome = state.outcome
    attempt_number = int(state.attempt_number)
    if outcome is not None:
        error = outcome.exception()
        if isinstance(error, _RetryableStatus):
            if error.status == 429:
                if error.retry_after is not None:
                    return min(LLM_ALLOWANCE_MAX_WAIT_SECONDS, max(0.0, error.retry_after))
                base_429: float = min(
                    LLM_ALLOWANCE_MAX_WAIT_SECONDS, 0.5 * 2 ** (attempt_number - 1)
                )
                return base_429 * random.uniform(0.5, 1.5)
            if error.retry_after is not None:
                return min(MAX_RETRY_AFTER_SECONDS, max(0.0, error.retry_after))
    base: float = 0.5 * 2 ** (attempt_number - 1)
    return min(MAX_BACKOFF_SECONDS, base * random.uniform(0.5, 1.5))


def _sleep(seconds: float) -> None:
    """Sleep between provider attempts through the module ``time.sleep``."""
    time.sleep(seconds)


def _token_count(usage: object, name: str) -> int:
    """Read a non-negative integer token count from ``usage``, defaulting to zero."""
    if not isinstance(usage, dict):
        return 0
    value = usage.get(name)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _parse_chat_completion(response: httpx.Response) -> LLMResponse:
    """Parse a Chat Completions HTTP response into an :class:`LLMResponse`.

    Raises :class:`LLMProviderError` for a non-JSON body, a non-object payload,
    an empty or malformed choice list, a missing/empty assistant content, or a
    finish reason other than ``stop``.
    """
    try:
        payload = response.json()
    except ValueError:
        raise LLMProviderError("LLM response is not valid JSON") from None
    if not isinstance(payload, dict):
        raise LLMProviderError("LLM response is not a JSON object")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LLMProviderError("LLM response has no choices")
    choice = choices[0]
    if not isinstance(choice, dict):
        raise LLMProviderError("LLM response choice is malformed")
    message = choice.get("message")
    if not isinstance(message, dict):
        raise LLMProviderError("LLM response has no message")
    finish = choice.get("finish_reason")
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise LLMProviderError(f"LLM response has empty content (finish reason {finish!r})")
    if finish != "stop":
        raise LLMProviderError(f"LLM response was incomplete (finish reason {finish!r})")
    finish_reason = "stop"
    usage = payload.get("usage")
    return LLMResponse(
        content=content,
        finish_reason=finish_reason,
        prompt_tokens=_token_count(usage, "prompt_tokens"),
        completion_tokens=_token_count(usage, "completion_tokens"),
    )


def _decode_cached_response(body: bytes, key: str) -> LLMResponse:
    """Decode a stored ``llm`` cache body back into an :class:`LLMResponse`."""
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise LLMProviderError(f"cached LLM response for {key} is not valid JSON") from None
    if not isinstance(payload, dict):
        raise LLMProviderError(f"cached LLM response for {key} is malformed")
    content = payload.get("content")
    finish_reason = payload.get("finish_reason")
    prompt_tokens = payload.get("prompt_tokens")
    completion_tokens = payload.get("completion_tokens")
    if (
        not isinstance(content, str)
        or not isinstance(finish_reason, str)
        or not isinstance(prompt_tokens, int)
        or isinstance(prompt_tokens, bool)
        or not isinstance(completion_tokens, int)
        or isinstance(completion_tokens, bool)
    ):
        raise LLMProviderError(f"cached LLM response for {key} is malformed")
    if finish_reason != "stop":
        raise LLMProviderError(
            f"cached LLM response for {key} is incomplete (finish reason {finish_reason!r})"
        )
    return LLMResponse(
        content=content,
        finish_reason=finish_reason,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )


class LLMProvider:
    """Chat Completions provider with raw-cache recording (decision A-46)."""

    request_key = staticmethod(request_key)

    def __init__(
        self,
        settings: Settings,
        *,
        cache: RawCache,
        mode: ProviderMode = "recorded",
        limiter: Any = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """Create a provider for ``settings`` over ``cache``.

        ``settings`` carries the optional ``llm_base_url``, ``llm_model``,
        ``llm_api_key`` and ``llm_extra_headers`` values read from the ``LLM_*``
        environment variables. ``cache`` is the raw cache whose ``llm`` endpoint
        stores recorded responses under ``<cik10>/<accession>__<request-sha12>``.
        ``mode`` is ``recorded`` (read cache only; the default), ``record``
        (call, then store) or ``live`` (call and store). ``limiter`` optionally
        injects the request rate limiter (an object with ``wait()`` or a
        callable; default: at most 1 request per second); ``transport``
        optionally injects an httpx transport for tests. Raises ``ValueError``
        for an unknown mode or a non-positive limiter rate.
        """
        if mode not in ("recorded", "record", "live"):
            raise ValueError(f"unknown provider mode {mode!r}")
        self.settings = settings
        self.cache = cache
        self.mode: ProviderMode = mode
        self.limiter: Any = limiter if limiter is not None else _IntervalLimiter()
        self._transport = transport

    def _wait_for_slot(self) -> None:
        """Pass through the injected limiter (``wait()`` or callable)."""
        wait = getattr(self.limiter, "wait", None)
        if callable(wait):
            wait()
            return
        if callable(self.limiter):
            self.limiter()
            return
        raise LLMProviderError("limiter must be callable or provide wait()")

    def _live_settings(self) -> tuple[str, str, str]:
        """Validate and return ``(base_url, model, api_key)`` for live calls.

        A missing value raises :class:`LLMProviderError` naming the ``LLM_*``
        variable, never its value.
        """
        missing: list[str] = []
        base_url = (self.settings.llm_base_url or "").strip()
        if not base_url:
            missing.append("LLM_BASE_URL")
        model = (self.settings.llm_model or "").strip()
        if not model:
            missing.append("LLM_MODEL")
        api_key = ""
        if self.settings.llm_api_key is not None:
            api_key = self.settings.llm_api_key.get_secret_value().strip()
        if not api_key:
            missing.append("LLM_API_KEY")
        if missing:
            raise LLMProviderError(
                "LLM provider is missing required setting(s): " + ", ".join(missing)
            )
        return base_url, model, api_key

    def _request_headers(self, api_key: str) -> dict[str, str]:
        """Build request headers with the bearer key and configured extras."""
        headers = {
            str(name): str(value) for name, value in (self.settings.llm_extra_headers or {}).items()
        }
        headers["Content-Type"] = "application/json"
        headers["Accept"] = "application/json"
        headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def _post_with_retries(
        self, url: str, payload: Mapping[str, Any], headers: Mapping[str, str]
    ) -> httpx.Response:
        """POST ``payload`` to ``url`` with rate limiting and retries.

        HTTP 429 gets one short retry; if it persists the provider raises
        :class:`LLMAllowanceExhaustedError` so a run can stop instead of
        spending requests document by document.
        """
        retrying = Retrying(
            stop=stop_after_attempt(MAX_ATTEMPTS),
            wait=_retry_wait,
            sleep=_sleep,
            retry=retry_if_exception_type((_RetryableStatus, httpx.TransportError)),
            reraise=True,
        )
        rate_limited = 0
        try:
            with httpx.Client(
                transport=self._transport,
                timeout=self.settings.llm_timeout_seconds,
            ) as client:
                for attempt in retrying:
                    with attempt:
                        self._wait_for_slot()
                        candidate = client.post(
                            url,
                            json=dict(payload),
                            headers=dict(headers),
                        )
                        if candidate.is_success:
                            return candidate
                        if candidate.status_code == 429 or 500 <= candidate.status_code < 600:
                            if candidate.status_code == 429:
                                rate_limited += 1
                                if rate_limited >= LLM_ALLOWANCE_ATTEMPTS:
                                    raise LLMAllowanceExhaustedError(
                                        "LLM allowance exhausted: endpoint returned HTTP 429 "
                                        f"on {rate_limited} attempts"
                                    )
                            retry_after = _parse_retry_after(candidate.headers.get("Retry-After"))
                            raise _RetryableStatus(candidate.status_code, retry_after)
                        raise LLMProviderError(
                            f"LLM endpoint returned HTTP {candidate.status_code}"
                        )
        except LLMProviderError:
            raise
        except _RetryableStatus as error:
            raise LLMProviderError(
                f"LLM request failed after {MAX_ATTEMPTS} attempts (HTTP {error.status})"
            ) from None
        except httpx.TransportError as error:
            raise LLMProviderError(
                f"LLM request failed after {MAX_ATTEMPTS} attempts ({type(error).__name__})"
            ) from None
        raise LLMProviderError("LLM request produced no response")  # pragma: no cover

    def complete(
        self,
        messages: Sequence[Message],
        *,
        cik: str,
        accession: str,
        extractor_version: str,
        temperature: float = 0.0,
        max_tokens: int = 1200,
    ) -> LLMResponse:
        """Return the assistant completion for ``messages``.

        ``messages`` is the chat prompt in order; ``cik`` is the issuer's
        zero-padded CIK (the cache directory), ``accession`` the filing's
        accession and ``extractor_version`` the prompt version, which with
        ``temperature`` (default ``0.0``) and ``max_tokens`` (default ``1200``)
        defines the request key. In ``recorded`` mode the latest cached body for
        the key is returned and a missing one raises :class:`MissingRecordingError`
        naming the key. In ``record`` and ``live`` modes the request is POSTed
        to ``{LLM_BASE_URL}/chat/completions`` with the bearer key, JSON
        response format and extra headers, a configured timeout
        (``LLM_TIMEOUT_SECONDS``, default 300 s), at most 1 request per second
        with retries on 5xx, timeouts and one short retry on 429; a cached
        response is reused in every mode so it is never paid for twice. A
        response whose finish reason is not ``stop`` is never stored or reused
        and raises :class:`LLMProviderError`; a persistent 429 raises
        :class:`LLMAllowanceExhaustedError`. The stored body holds only
        ``content``, ``finish_reason``, ``prompt_tokens`` and
        ``completion_tokens``. A missing live setting raises
        :class:`LLMProviderError` naming the variable (never its value); an
        HTTP, transport, non-JSON or empty-choice response raises
        :class:`LLMProviderError`.
        """
        key = request_key(
            messages,
            accession=accession,
            extractor_version=extractor_version,
            temperature=temperature,
        )
        cached = self.cache.latest(LLM_CACHE_ENDPOINT, cik, key)
        if cached is not None:
            return _decode_cached_response(cached, key)
        if self.mode == "recorded":
            raise MissingRecordingError(f"no recorded LLM response for key {key}")
        base_url, model, api_key = self._live_settings()
        try:
            url = llm_url(base_url)
        except ValueError:
            raise LLMProviderError(
                "LLM_BASE_URL must be an http or https URL with a host"
            ) from None
        payload = {
            "model": model,
            "messages": _message_payloads(messages),
            "temperature": float(temperature),
            "max_tokens": int(max_tokens),
            "response_format": {"type": "json_object"},
        }
        response = self._post_with_retries(url, payload, self._request_headers(api_key))
        parsed = _parse_chat_completion(response)
        stored = {
            "content": parsed.content,
            "finish_reason": parsed.finish_reason,
            "prompt_tokens": parsed.prompt_tokens,
            "completion_tokens": parsed.completion_tokens,
        }
        body = _canonical_json(stored)
        self.cache.write(
            LLM_CACHE_ENDPOINT,
            cik,
            key,
            body,
            url=url,
            http_status=response.status_code,
        )
        return parsed
