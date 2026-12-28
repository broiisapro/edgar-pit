"""Tests for the LLM provider and its recorded raw-cache endpoint (decision A-46)."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import respx
from hypothesis import given
from hypothesis import strategies as st

from edgarpit.config import Settings
from edgarpit.llm import provider
from edgarpit.llm.provider import (
    LLM_CACHE_ENDPOINT,
    LLMAllowanceExhaustedError,
    LLMProvider,
    LLMProviderError,
    LLMResponse,
    Message,
    MissingRecordingError,
    ProviderMode,
    request_key,
)
from edgarpit.rawcache import RawCache
from edgarpit.sec_client import llm_url

CIK = "0000320193"
ACCESSION = "0000320193-25-000080"
BASE_URL = "https://llm.example/v1"
ENDPOINT = f"{BASE_URL}/chat/completions"
SECRET = "sk-test-secret-key-never-leak"
MODEL = "test-model-id"


class RecordingLimiter:
    """Limiter stub that records every wait without sleeping."""

    def __init__(self) -> None:
        self.waits = 0

    def wait(self) -> None:
        self.waits += 1


class FakeTime:
    """Deterministic monotonic clock and sleeper for the default limiter."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "llm_base_url": BASE_URL,
        "llm_model": MODEL,
        "llm_api_key": SECRET,
        "llm_extra_headers": {"X-Title": "edgar-pit"},
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def messages() -> list[Message]:
    return [
        Message(role="system", content="Return JSON guidance items."),
        Message(role="user", content="Revenue is expected to be $10 billion to $12 billion."),
    ]


def completion_payload(
    content: str = '{"items": []}',
    *,
    finish_reason: str = "stop",
    prompt_tokens: int = 123,
    completion_tokens: int = 45,
) -> dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": MODEL,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def complete(provider: LLMProvider, *, accession: str = ACCESSION) -> LLMResponse:
    return provider.complete(
        messages(),
        cik=CIK,
        accession=accession,
        extractor_version="prompt-v1",
    )


def test_request_key_shape_stability_and_inputs() -> None:
    key = request_key(messages(), accession=ACCESSION, extractor_version="prompt-v1")
    assert key == request_key(messages(), accession=ACCESSION, extractor_version="prompt-v1")
    prefix, separator, digest = key.partition("__")
    assert prefix == ACCESSION
    assert separator == "__"
    assert len(digest) == 12
    assert all(char in "0123456789abcdef" for char in digest)
    assert key != request_key(messages(), accession=ACCESSION, extractor_version="prompt-v2")
    assert key != request_key(
        messages(), accession=ACCESSION, extractor_version="prompt-v1", temperature=0.2
    )
    assert key != request_key(messages()[:1], accession=ACCESSION, extractor_version="prompt-v1")
    assert key != request_key(
        messages(), accession="0000320193-25-000081", extractor_version="prompt-v1"
    )


def test_request_key_rejects_empty_accession_and_version() -> None:
    with pytest.raises(ValueError, match="accession"):
        request_key(messages(), accession="", extractor_version="prompt-v1")
    with pytest.raises(ValueError, match="extractor_version"):
        request_key(messages(), accession=ACCESSION, extractor_version="")


@given(
    pairs=st.lists(
        st.tuples(st.sampled_from(["system", "user", "assistant"]), st.text(max_size=60)),
        max_size=4,
    ),
    temperature=st.sampled_from([0.0, 0.2, 1.0]),
    extractor_version=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyz0123456789-", min_size=1, max_size=20
    ),
)
def test_request_key_is_invariant_to_dict_field_order(
    pairs: list[tuple[str, str]],
    temperature: float,
    extractor_version: str,
) -> None:
    # Hypothesis varies dict insertion order with the mapping constructor; the
    # canonical request JSON sorts keys, so the key cannot depend on it.
    ordered: Sequence[Message] = [
        Message(**{"role": role, "content": content}) for role, content in pairs
    ]
    reordered: Sequence[Message] = [
        Message(**dict(reversed(list({"role": role, "content": content}.items()))))
        for role, content in pairs
    ]
    assert request_key(
        ordered,
        accession=ACCESSION,
        extractor_version=extractor_version,
        temperature=temperature,
    ) == request_key(
        reordered,
        accession=ACCESSION,
        extractor_version=extractor_version,
        temperature=temperature,
    )


def test_canonical_json_is_independent_of_mapping_order() -> None:
    first = {"b": 1, "a": {"z": [{"y": 2, "x": 1}], "w": "é"}}
    second = {"a": {"w": "é", "z": [{"x": 1, "y": 2}]}, "b": 1}
    assert provider._canonical_json(first) == provider._canonical_json(second)


def test_recorded_mode_reads_cached_body_without_settings_or_network(tmp_path: Path) -> None:
    cache = RawCache(tmp_path)
    key = request_key(messages(), accession=ACCESSION, extractor_version="prompt-v1")
    stored = {
        "content": '{"items": [{"metric": "revenue"}]}',
        "finish_reason": "stop",
        "prompt_tokens": 10,
        "completion_tokens": 7,
    }
    cache.write(
        "llm",
        CIK,
        key,
        json.dumps(stored).encode("utf-8"),
        url=ENDPOINT,
        http_status=200,
    )
    provider_instance = LLMProvider(Settings(_env_file=None), cache=cache, mode="recorded")
    with respx.mock(assert_all_called=False) as mock:
        result = complete(provider_instance)
        assert len(mock.calls) == 0
    assert result == LLMResponse(
        content=stored["content"],
        finish_reason="stop",
        prompt_tokens=10,
        completion_tokens=7,
    )


def test_recorded_mode_missing_response_names_the_key(tmp_path: Path) -> None:
    cache = RawCache(tmp_path)
    provider_instance = LLMProvider(Settings(_env_file=None), cache=cache, mode="recorded")
    key = request_key(messages(), accession=ACCESSION, extractor_version="prompt-v1")
    with respx.mock(assert_all_called=False) as mock:
        with pytest.raises(MissingRecordingError, match=key):
            complete(provider_instance)
        assert len(mock.calls) == 0
    assert cache.manifest_rows() == []


@pytest.mark.parametrize("mode", ["record", "live"])
def test_record_and_live_post_store_only_the_allowed_fields(
    mode: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    cache = RawCache(tmp_path)
    limiter = RecordingLimiter()
    provider_instance = LLMProvider(
        make_settings(), cache=cache, mode=cast(ProviderMode, mode), limiter=limiter
    )
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(ENDPOINT).mock(
            return_value=httpx.Response(200, json=completion_payload())
        )
        response = complete(provider_instance)

    assert response == LLMResponse(
        content='{"items": []}', finish_reason="stop", prompt_tokens=123, completion_tokens=45
    )
    assert route.call_count == 1
    assert limiter.waits == 1
    request = route.calls[0].request
    assert request.method == "POST"
    assert request.headers["Authorization"] == f"Bearer {SECRET}"
    assert request.headers["Content-Type"] == "application/json"
    assert request.headers["X-Title"] == "edgar-pit"
    body = json.loads(request.content)
    assert body == {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": "Return JSON guidance items."},
            {"role": "user", "content": "Revenue is expected to be $10 billion to $12 billion."},
        ],
        "temperature": 0.0,
        "max_tokens": 1200,
        "response_format": {"type": "json_object"},
    }

    key = request_key(messages(), accession=ACCESSION, extractor_version="prompt-v1")
    assert key in cache.keys("llm", CIK)
    stored = cache.latest("llm", CIK, key)
    assert stored is not None
    assert json.loads(stored) == {
        "content": '{"items": []}',
        "finish_reason": "stop",
        "prompt_tokens": 123,
        "completion_tokens": 45,
    }
    assert "model" not in stored.decode("utf-8")
    assert MODEL.encode() not in stored
    assert SECRET.encode() not in stored

    rows = cache.manifest_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["endpoint"] == "llm"
    assert row["cik"] == CIK
    assert row["url"] == ENDPOINT
    assert row["http_status"] == 200
    assert row["bytes"] == len(stored)
    assert row["path"].startswith(f"raw/llm/{CIK}/{key}/")
    assert row["path"].endswith(".json.zst")
    report = cache.verify()
    assert report.ok
    assert report.inventory == {CIK: {"llm": 1}}

    # The secret, model id and headers never appear anywhere in the cache tree.
    for path in tmp_path.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            assert SECRET.encode() not in data
            assert MODEL.encode() not in data
            assert b"Authorization" not in data
    assert SECRET not in caplog.text
    assert "Bearer" not in caplog.text


def test_timeout_setting_is_configurable_and_positive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert Settings(_env_file=None).llm_timeout_seconds == 300.0
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "240")
    assert Settings(_env_file=None).llm_timeout_seconds == 240.0
    for bad in (0, -1):
        with pytest.raises(ValueError):
            Settings(_env_file=None, llm_timeout_seconds=bad)

    cache = RawCache(tmp_path)
    instance = LLMProvider(
        make_settings(llm_timeout_seconds=245.0),
        cache=cache,
        mode="live",
        limiter=RecordingLimiter(),
    )
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(ENDPOINT).mock(
            return_value=httpx.Response(200, json=completion_payload())
        )
        complete(instance)
    timeouts = route.calls[0].request.extensions["timeout"]
    assert timeouts["read"] == 245.0
    assert timeouts["connect"] == 245.0


def test_non_stop_finish_reason_is_never_stored_or_reused(tmp_path: Path) -> None:
    cache = RawCache(tmp_path)
    limiter = RecordingLimiter()
    instance = LLMProvider(make_settings(), cache=cache, mode="live", limiter=limiter)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(ENDPOINT).mock(
            side_effect=[
                httpx.Response(200, json=completion_payload(finish_reason="length")),
                httpx.Response(200, json=completion_payload()),
            ]
        )
        with pytest.raises(LLMProviderError, match="finish reason 'length'"):
            complete(instance)
        assert cache.manifest_rows() == []
        assert not (tmp_path / "raw" / "llm").exists()
        assert complete(instance) == LLMResponse(
            content='{"items": []}', finish_reason="stop", prompt_tokens=123, completion_tokens=45
        )
        assert route.call_count == 2
    assert len(cache.manifest_rows()) == 1


@pytest.mark.parametrize("mode", ["recorded", "record", "live"])
def test_cached_non_stop_response_is_never_reused(mode: str, tmp_path: Path) -> None:
    cache = RawCache(tmp_path)
    key = request_key(messages(), accession=ACCESSION, extractor_version="prompt-v1")
    stored = {
        "content": '{"items": []}',
        "finish_reason": "length",
        "prompt_tokens": 5,
        "completion_tokens": 2,
    }
    cache.write(
        "llm",
        CIK,
        key,
        json.dumps(stored).encode("utf-8"),
        url=ENDPOINT,
        http_status=200,
    )
    instance = LLMProvider(
        make_settings(), cache=cache, mode=cast(ProviderMode, mode), limiter=RecordingLimiter()
    )
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(ENDPOINT).mock(
            return_value=httpx.Response(200, json=completion_payload())
        )
        with pytest.raises(LLMProviderError, match="finish reason 'length'"):
            complete(instance)
        assert route.call_count == 0


def test_persistent_429_stops_after_one_short_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(provider, "_sleep", sleeps.append)
    cache = RawCache(tmp_path)
    limiter = RecordingLimiter()
    instance = LLMProvider(make_settings(), cache=cache, mode="live", limiter=limiter)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(ENDPOINT).mock(
            return_value=httpx.Response(429, headers={"Retry-After": "120"})
        )
        with pytest.raises(LLMAllowanceExhaustedError, match="HTTP 429"):
            complete(instance)
    assert provider.LLM_ALLOWANCE_ATTEMPTS == 2
    assert route.call_count == 2
    assert limiter.waits == 2
    assert sleeps == [provider.LLM_ALLOWANCE_MAX_WAIT_SECONDS]
    assert cache.manifest_rows() == []


def test_cached_response_is_reused_in_every_mode_and_never_paid_twice(tmp_path: Path) -> None:
    cache = RawCache(tmp_path)
    limiter = RecordingLimiter()
    first = LLMProvider(make_settings(), cache=cache, mode="record", limiter=limiter)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(ENDPOINT).mock(
            return_value=httpx.Response(200, json=completion_payload())
        )
        first_response = complete(first)
        assert route.call_count == 1
        second_response = complete(first)
        assert route.call_count == 1
    assert first_response == second_response
    assert limiter.waits == 1

    # Every mode and every configured model id reuses the same recorded body.
    for mode in cast(tuple[ProviderMode, ...], ("recorded", "record", "live")):
        other = LLMProvider(
            make_settings(llm_model="another-model-id"),
            cache=cache,
            mode=mode,
            limiter=limiter,
        )
        with respx.mock(assert_all_called=False) as mock:
            route = mock.post(ENDPOINT).mock(return_value=httpx.Response(500))
            assert complete(other) == first_response
            assert route.call_count == 0
    assert limiter.waits == 1


def test_request_key_excludes_the_model_id(tmp_path: Path) -> None:
    cache = RawCache(tmp_path)
    recorded_provider = LLMProvider(
        make_settings(llm_model="model-one"), cache=cache, mode="record"
    )
    with respx.mock(assert_all_called=False) as mock:
        mock.post(ENDPOINT).mock(return_value=httpx.Response(200, json=completion_payload()))
        baseline = complete(recorded_provider)
    replay = LLMProvider(make_settings(llm_model="model-two"), cache=cache, mode="live")
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(ENDPOINT).mock(
            return_value=httpx.Response(200, json=completion_payload("x"))
        )
        assert complete(replay) == baseline
        assert route.call_count == 0


def test_missing_live_settings_name_the_variable_and_never_the_value(tmp_path: Path) -> None:
    for mode in cast(tuple[ProviderMode, ...], ("record", "live")):
        cache = RawCache(tmp_path / mode)
        unset = LLMProvider(Settings(_env_file=None), cache=cache, mode=mode)
        with pytest.raises(LLMProviderError) as missing_all:
            complete(unset)
        message = str(missing_all.value)
        assert "LLM_BASE_URL" in message
        assert "LLM_MODEL" in message
        assert "LLM_API_KEY" in message

        partial = LLMProvider(
            Settings(
                _env_file=None,
                llm_model="some-model-value",
                llm_api_key="sk-secret-value",
            ),
            cache=cache,
            mode=mode,
        )
        with pytest.raises(LLMProviderError) as missing_base:
            complete(partial)
        text = str(missing_base.value)
        assert "LLM_BASE_URL" in text
        assert "sk-secret-value" not in text
        assert "some-model-value" not in text


def test_invalid_base_url_raises_provider_error_without_echoing_it(tmp_path: Path) -> None:
    cache = RawCache(tmp_path)
    instance = LLMProvider(
        make_settings(llm_base_url="not-a-url"),
        cache=cache,
        mode="live",
    )
    with pytest.raises(LLMProviderError, match="LLM_BASE_URL") as info:
        complete(instance)
    assert "not-a-url" not in str(info.value)
    assert SECRET not in str(info.value)


@pytest.mark.parametrize(
    ("response", "match"),
    [
        (httpx.Response(200, text="not json"), "not valid JSON"),
        (httpx.Response(200, json={"choices": []}), "no choices"),
        (httpx.Response(200, json={"choices": [{"message": {"content": ""}}]}), "empty content"),
        (httpx.Response(200, json={"choices": [{}]}), "no message"),
    ],
)
def test_non_json_or_empty_choice_raises_and_stores_nothing(
    response: httpx.Response, match: str, tmp_path: Path
) -> None:
    cache = RawCache(tmp_path)
    instance = LLMProvider(make_settings(), cache=cache, mode="live")
    with respx.mock(assert_all_called=False) as mock:
        mock.post(ENDPOINT).mock(return_value=response)
        with pytest.raises(LLMProviderError, match=match):
            complete(instance)
    assert cache.manifest_rows() == []
    assert not (tmp_path / "raw" / "llm").exists()


def test_retries_on_429_and_5xx_with_retry_after_and_backoff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(provider, "_sleep", sleeps.append)
    cache = RawCache(tmp_path)
    limiter = RecordingLimiter()
    instance = LLMProvider(make_settings(), cache=cache, mode="live", limiter=limiter)
    responses = [
        httpx.Response(429, headers={"Retry-After": "0"}),
        httpx.Response(502),
        httpx.Response(200, json=completion_payload()),
    ]
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(ENDPOINT).mock(side_effect=responses)
        result = complete(instance)
    assert result.prompt_tokens == 123
    assert route.call_count == 3
    assert limiter.waits == 3
    assert sleeps[0] == 0.0
    assert len(sleeps) == 2 and sleeps[1] > 0.0


def test_retries_on_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(provider, "_sleep", sleeps.append)
    cache = RawCache(tmp_path)
    limiter = RecordingLimiter()
    instance = LLMProvider(make_settings(), cache=cache, mode="live", limiter=limiter)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(ENDPOINT).mock(
            side_effect=[
                httpx.ReadTimeout("timed out"),
                httpx.Response(200, json=completion_payload()),
            ]
        )
        result = complete(instance)
    assert result.content == '{"items": []}'
    assert route.call_count == 2
    assert limiter.waits == 2
    assert len(sleeps) == 1 and sleeps[0] > 0.0


def test_retries_stop_after_the_attempt_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(provider, "_sleep", sleeps.append)
    cache = RawCache(tmp_path)
    limiter = RecordingLimiter()
    instance = LLMProvider(make_settings(), cache=cache, mode="live", limiter=limiter)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(ENDPOINT).mock(return_value=httpx.Response(503))
        with pytest.raises(LLMProviderError, match="503"):
            complete(instance)
    assert route.call_count == provider.MAX_ATTEMPTS
    assert limiter.waits == provider.MAX_ATTEMPTS
    assert len(sleeps) == provider.MAX_ATTEMPTS - 1
    assert cache.manifest_rows() == []


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_non_retryable_4xx_is_not_retried(status: int, tmp_path: Path) -> None:
    cache = RawCache(tmp_path)
    limiter = RecordingLimiter()
    instance = LLMProvider(make_settings(), cache=cache, mode="live", limiter=limiter)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(ENDPOINT).mock(return_value=httpx.Response(status))
        with pytest.raises(LLMProviderError, match=f"HTTP {status}"):
            complete(instance)
    assert route.call_count == 1
    assert limiter.waits == 1
    assert cache.manifest_rows() == []


def test_secret_never_leaks_in_errors_or_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    cache = RawCache(tmp_path)
    instance = LLMProvider(make_settings(), cache=cache, mode="live")
    with respx.mock(assert_all_called=False) as mock:
        mock.post(ENDPOINT).mock(return_value=httpx.Response(401, text=f"bad key {SECRET}"))
        with pytest.raises(LLMProviderError) as failed:
            complete(instance)
    assert SECRET not in str(failed.value)
    assert SECRET not in caplog.text
    assert list(tmp_path.rglob("*")) == []


def test_default_limiter_enforces_at_most_one_request_per_second(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeTime()
    monkeypatch.setattr(provider, "time", fake)
    limiter = provider._IntervalLimiter(1.0)
    limiter.wait()
    assert fake.sleeps == []
    limiter.wait()
    limiter.wait()
    assert len(fake.sleeps) == 2
    assert all(seconds >= 1.0 for seconds in fake.sleeps)

    cache = RawCache(tmp_path)
    instance = LLMProvider(make_settings(), cache=cache, mode="live")
    assert isinstance(instance.limiter, provider._IntervalLimiter)
    with respx.mock(assert_all_called=False) as mock:
        mock.post(ENDPOINT).mock(
            side_effect=[
                httpx.Response(200, json=completion_payload()),
                httpx.Response(200, json=completion_payload()),
            ]
        )
        complete(instance, accession="0000320193-25-000080")
        complete(instance, accession="0000320193-25-000081")
    assert all(seconds >= 1.0 for seconds in fake.sleeps)


def test_llm_url_builds_the_chat_completions_endpoint() -> None:
    assert llm_url("https://llm.example/v1") == "https://llm.example/v1/chat/completions"
    assert llm_url("https://llm.example/v1/") == "https://llm.example/v1/chat/completions"
    with pytest.raises(ValueError, match="LLM_BASE_URL"):
        llm_url("ftp://llm.example/v1")


def test_cache_endpoint_constant_is_the_llm_endpoint() -> None:
    assert LLM_CACHE_ENDPOINT == "llm"
