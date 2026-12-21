"""Tests for :mod:`edgarpit.config`."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from edgarpit.config import ConfigError, Settings, validate_user_agent

VALID_USER_AGENTS = [
    "Jane Doe jane@example.com",
    "Jane Doe jane.doe@example.com",
    "Acme Research ops@acme.co.uk",
    "a b c@d.io",
]

INVALID_USER_AGENTS = [
    "",
    "Jane Doe",
    "jane@example.com",
    "Jane <jane@example.com>",
    "jane@example.com Jane",
    "Jane Doe jane@example",
    "Jane Doe @example.com",
    "Jane Doe jane@@example.com",
]


@pytest.mark.parametrize("value", VALID_USER_AGENTS)
def test_validate_user_agent_accepts_name_and_email(value: str) -> None:
    assert validate_user_agent(value) == value


@pytest.mark.parametrize("value", INVALID_USER_AGENTS)
def test_validate_user_agent_rejects_malformed_values(value: str) -> None:
    with pytest.raises(ConfigError):
        validate_user_agent(value)


def test_validate_user_agent_strips_surrounding_whitespace() -> None:
    assert validate_user_agent("  Jane Doe jane@example.com  ") == "Jane Doe jane@example.com"


def test_settings_defaults() -> None:
    settings = Settings(_env_file=None)
    assert settings.sec_user_agent is None
    assert settings.rate_limit_rps == 5.0
    assert settings.edgarpit_db == Path("/tmp/ep/edgarpit.duckdb")


def test_settings_load_from_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SEC_USER_AGENT", "Jane Doe jane@example.com")
    monkeypatch.setenv("EDGARPIT_RATE_LIMIT_RPS", "3")
    monkeypatch.setenv("EDGARPIT_DB", str(tmp_path / "custom.duckdb"))

    settings = Settings(_env_file=None)

    assert settings.sec_user_agent == "Jane Doe jane@example.com"
    assert settings.rate_limit_rps == 3.0
    assert settings.edgarpit_db == tmp_path / "custom.duckdb"


def test_settings_rate_limit_bounds() -> None:
    assert Settings(_env_file=None, rate_limit_rps=5).rate_limit_rps == 5
    assert Settings(_env_file=None, rate_limit_rps=0.5).rate_limit_rps == 0.5
    for bad in (0, -1, 5.01, 10):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, rate_limit_rps=bad)


def test_settings_reject_non_numeric_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EDGARPIT_RATE_LIMIT_RPS", "fast")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


# --- Phase 3 LLM provider settings (decision A-46) --------------------------

LLM_ENV = (
    "LLM_BASE_URL",
    "LLM_MODEL",
    "LLM_EXTRA_HEADERS",
    "LLM_API_KEY",
)


def _clear_llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in LLM_ENV:
        monkeypatch.delenv(name, raising=False)


def test_llm_settings_are_optional_and_default_to_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_llm_env(monkeypatch)
    settings = Settings(_env_file=None)
    assert settings.llm_base_url is None
    assert settings.llm_model is None
    assert settings.llm_api_key is None
    assert settings.llm_extra_headers == {}


def test_llm_settings_load_from_environment_without_exposing_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("LLM_MODEL", "test-model-id")
    monkeypatch.setenv("LLM_API_KEY", "sk-test-secret-value")
    monkeypatch.setenv("LLM_EXTRA_HEADERS", '{"X-Title":"edgar-pit","X-Trace":"42"}')

    settings = Settings(_env_file=None)

    assert settings.llm_base_url == "https://llm.example/v1"
    assert settings.llm_model == "test-model-id"
    assert settings.llm_api_key is not None
    assert settings.llm_api_key.get_secret_value() == "sk-test-secret-value"
    assert settings.llm_extra_headers == {"X-Title": "edgar-pit", "X-Trace": "42"}
    # The key is a SecretStr and never appears in a representation or dump.
    assert "sk-test-secret-value" not in repr(settings)
    assert "sk-test-secret-value" not in str(settings)
    assert "sk-test-secret-value" not in settings.model_dump_json()
    assert "sk-test-secret-value" not in str(settings.model_dump())


@pytest.mark.parametrize("bad_headers", ["not-json", '["X-Title"]', '{"X-Trace": 1}'])
def test_llm_extra_headers_must_be_a_json_object_of_strings(
    monkeypatch: pytest.MonkeyPatch, bad_headers: str
) -> None:
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("LLM_EXTRA_HEADERS", bad_headers)
    with pytest.raises(ValueError):
        Settings(_env_file=None)


def test_env_example_has_llm_placeholders_and_no_real_values() -> None:
    example = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")
    assert "LLM_MODEL=<model-id>" in example
    assert "LLM_BASE_URL=https://<llm-endpoint>" in example
    assert "LLM_API_KEY=<api-key>" in example
    assert "sk-" not in example
