"""LLM provider for Phase 3 guidance extraction (decision A-46).

``edgarpit/llm/provider.py`` freezes the provider contract: a Chat
Completions-compatible client over httpx that reads recorded responses from the
raw cache by default and calls, then records, only in live modes. Responses are
stored in the ``llm`` raw-cache endpoint and never carry the model id.
"""
