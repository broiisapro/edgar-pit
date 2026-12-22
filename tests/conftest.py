"""Shared pytest fixtures.

The environment is isolated from the developer's shell: settings tests must not
depend on (or be broken by) locally exported ``SEC_USER_AGENT``, ``EDGARPIT_*``
or ``LLM_*`` variables (dbt loads a parent ``.env`` file into the process
environment on import, so the LLM settings must be cleared per test too).
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolated_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "SEC_USER_AGENT",
        "EDGARPIT_DB",
        "EDGARPIT_RATE_LIMIT_RPS",
        "LLM_BASE_URL",
        "LLM_MODEL",
        "LLM_API_KEY",
        "LLM_EXTRA_HEADERS",
    ):
        monkeypatch.delenv(name, raising=False)
