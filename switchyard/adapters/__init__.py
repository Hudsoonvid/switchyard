from __future__ import annotations

from ..providers import get_provider
from .base import StreamHandle, UpstreamError, Usage
from .gemini import GeminiAdapter
from .openai_compat import OpenAICompatAdapter

_CACHE: dict[str, object] = {}


def adapter_for(provider_id: str):
    if provider_id not in _CACHE:
        prov = get_provider(provider_id)
        _CACHE[provider_id] = GeminiAdapter(prov) if prov.kind == "gemini" else OpenAICompatAdapter(prov)
    return _CACHE[provider_id]


__all__ = ["adapter_for", "StreamHandle", "UpstreamError", "Usage"]
