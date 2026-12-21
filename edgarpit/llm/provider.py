"""Chat Completions-compatible LLM provider with recorded, record and live modes (decision A-46).

The contract is frozen here; the bodies raise ``NotImplementedError`` until
implemented. A request is identified by its messages, temperature and extractor
version (the
model id is deliberately excluded), hashed to a 12-hex-character key under
``<accession>__<request-sha12>``. Recorded mode answers only from the ``llm``
raw-cache endpoint and fails with :class:`MissingRecordingError` when the key is
absent; record and live modes call ``{LLM_BASE_URL}/chat/completions`` and store
only the assistant content, finish reason and token counts (never the model
name, headers or key).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from edgarpit.config import Settings
from edgarpit.rawcache import RawCache

ProviderMode = Literal["recorded", "record", "live"]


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
    keys) covering the messages, temperature and extractor version, but never
    the model id, so the same request maps to the same cached response whatever
    model id is configured. Raises ``NotImplementedError`` until implemented.
    """
    raise NotImplementedError("request_key is not implemented yet")


class LLMProviderError(Exception):
    """Base class for LLM provider failures.

    Missing or malformed live settings name the variable without its value, and
    transport, HTTP or response-shape failures are reported through this class.
    """


class MissingRecordingError(LLMProviderError):
    """Recorded mode has no cached response for the request key."""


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
        injects the request rate limiter (default: at most 1 request per second
        through the repository limiter); ``transport`` optionally injects an
        httpx transport for tests. Raises ``NotImplementedError`` until
        implemented.
        """
        raise NotImplementedError("LLMProvider is not implemented yet")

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
        response format and extra headers, at most 1 request per second with
        retries on 429, 5xx and timeouts; a cached response is reused in every
        mode so it is never paid for twice. The stored body holds only
        ``content``, ``finish_reason``, ``prompt_tokens`` and
        ``completion_tokens``. A missing live setting raises
        :class:`LLMProviderError` naming the variable (never its value); an
        HTTP, transport, non-JSON or empty-choice response raises
        :class:`LLMProviderError`. Raises ``NotImplementedError`` until
        implemented.
        """
        raise NotImplementedError("LLMProvider.complete is not implemented yet")
