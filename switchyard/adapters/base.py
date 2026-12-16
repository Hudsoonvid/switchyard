"""Shared adapter types."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable

import httpx

RETRYABLE = {402, 408, 409, 425, 429, 500, 502, 503, 504, 520, 522, 524, 529}


class UpstreamError(Exception):
    """A provider said no. `retryable` means: try the next account/model."""

    def __init__(self, status: int, message: str, *, retry_after: float | None = None, body: Any = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after
        self.body = body

    @property
    def retryable(self) -> bool:
        return self.status in RETRYABLE or self.status in (401, 403) or self.status == 0

    @property
    def auth_problem(self) -> bool:
        return self.status in (401, 403)

    @property
    def out_of_credit(self) -> bool:
        return self.status == 402

    def cooldown_seconds(self) -> float:
        if self.retry_after:
            return min(float(self.retry_after), 3600)
        if self.status == 429:
            return 45
        if self.status == 402:
            return 900
        if self.auth_problem:
            return 600
        return 15


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float | None = None   # exact cost when the provider reports it
    estimated: bool = False


@dataclass
class StreamHandle:
    """An upstream stream that already returned 200 OK. Iterate `chunks()` for SSE bytes."""

    iterator_factory: Callable[[], AsyncIterator[bytes]]
    close: Callable[[], Awaitable[None]]
    usage: Usage = field(default_factory=Usage)
    first_token_at: float | None = None
    text_chars: int = 0
    started_at: float = field(default_factory=time.time)

    async def chunks(self) -> AsyncIterator[bytes]:
        try:
            async for b in self.iterator_factory():
                yield b
        finally:
            await self.close()


def parse_retry_after(resp: httpx.Response) -> float | None:
    value = resp.headers.get("retry-after")
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def error_from_response(resp: httpx.Response, raw: bytes) -> UpstreamError:
    text = raw.decode(errors="replace")
    message = text[:500]
    body: Any = None
    try:
        body = json.loads(text)
        err = body.get("error") if isinstance(body, dict) else None
        if isinstance(err, dict):
            message = err.get("message") or message
        elif isinstance(err, str):
            message = err
        elif isinstance(body, list) and body and isinstance(body[0], dict):
            message = body[0].get("error", {}).get("message", message)
    except (json.JSONDecodeError, AttributeError):
        pass
    return UpstreamError(resp.status_code, message, retry_after=parse_retry_after(resp), body=body)


def sse(obj: Any) -> bytes:
    return f"data: {json.dumps(obj, separators=(',', ':'))}\n\n".encode()


SSE_DONE = b"data: [DONE]\n\n"
