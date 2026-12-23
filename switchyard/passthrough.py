"""Bring your own subscription: Claude Code and Codex keep their own sign-in,
Switchyard just passes the request on to that provider.

Switchyard never runs the login and never stores the token. The CLI sends its
own `Authorization` header, plus a router key in `x-api-key` so Switchyard knows
who is calling. Nothing here pools, rotates or swaps subscription logins: one
caller's token is only ever used for that caller's request.
"""

from __future__ import annotations

import fnmatch
import json
import time
from typing import Callable, Mapping

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .db import Database


class Target:
    def __init__(self, provider: str, client_name: str, upstream: str, routes: tuple[str, ...]):
        self.provider, self.client_name, self.upstream, self.routes = provider, client_name, upstream, routes


# The only upstream paths that can be reached, so this can't be used as an open proxy.
TARGETS = {
    "anthropic": Target("anthropic", "Claude Code", "https://api.anthropic.com",
                        ("v1/messages", "v1/messages/count_tokens", "v1/models", "v1/models/*")),
    "codex": Target("openai", "Codex", "https://chatgpt.com/backend-api/codex",
                    ("responses", "responses/compact", "models")),
}

HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
              "transfer-encoding", "upgrade", "content-length"}
# never sent upstream: our router key, dashboard cookie, and anything describing this hop
DROP_REQUEST = HOP_BY_HOP | {"host", "x-api-key", "cookie", "accept-encoding", "forwarded", "x-forwarded-for",
                             "x-forwarded-host", "x-forwarded-proto", "x-real-ip"}
# httpx hands us decompressed bytes, so the encoding header must go too
DROP_RESPONSE = HOP_BY_HOP | {"content-encoding", "set-cookie"}


class _UsageMeter:
    """Reads token counts out of a response as it streams past, without changing it."""

    def __init__(self, sse: bool):
        self.sse, self.buf = sse, b""
        self.prompt = self.completion = 0

    def feed(self, chunk: bytes) -> None:
        self.buf += chunk
        if self.sse:
            *lines, self.buf = self.buf.split(b"\n")
            for line in lines:
                if line.startswith(b"data:") and b'"usage"' in line:
                    self._read(line[5:])
        if len(self.buf) > 4_000_000:  # give up counting rather than hold a huge body
            self.buf = b""

    def finish(self) -> None:
        if self.buf:
            self._read(self.buf[5:] if self.sse and self.buf.startswith(b"data:") else self.buf)

    def _read(self, raw: bytes) -> None:
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return
        if not isinstance(data, dict):
            return
        inner = data.get("message") or data.get("response") or {}
        usage = data.get("usage") or (inner.get("usage") if isinstance(inner, dict) else None)
        if not isinstance(usage, dict):
            return
        prompt = sum(usage.get(k) or 0 for k in
                     ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        self.prompt = max(self.prompt, prompt)
        self.completion = max(self.completion, usage.get("output_tokens") or 0)


def _error(status: int, message: str) -> JSONResponse:
    # both CLIs read {"error": {"message": ...}}; "type": "error" is what Anthropic clients expect
    return JSONResponse({"type": "error", "error": {"type": "invalid_request_error", "message": message}},
                        status_code=status)


def mount(app: FastAPI, db: Database, client: Callable[[], httpx.AsyncClient],
          check_key: Callable[[str], dict],
          on_usage: Callable[[int, str, Mapping[str, str]], None]) -> None:
    async def forward(name: str, path: str, request: Request) -> Response:
        target = TARGETS[name]
        if not any(fnmatch.fnmatchcase(path, p) for p in target.routes) or ".." in path:
            return _error(404, f"Switchyard does not pass /{name}/{path} through.")
        key_row = check_key(request.headers.get("x-api-key", ""))

        auth = request.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not token or token.startswith("sy-"):
            return _error(401, f"No subscription sign-in on this request. Sign in to {target.client_name} "
                               "and put the Switchyard router key in the x-api-key header, not Authorization.")

        body = await request.body()
        model, streaming = "", False
        try:
            parsed = json.loads(body)
            model, streaming = str(parsed.get("model") or ""), bool(parsed.get("stream"))
        except (ValueError, UnicodeDecodeError, AttributeError):
            pass  # no body, or compressed: forwarded untouched either way
        allowed = [p for p in (key_row.get("allowed_models") or "").split(",") if p]
        if allowed and request.method == "POST" and not any(
                fnmatch.fnmatch(f"{target.provider}/{model}", p) for p in allowed):
            return _error(403, "This router key is not allowed to use that model.")

        headers = [(k, v) for k, v in request.headers.items() if k.lower() not in DROP_REQUEST]
        headers.append(("accept-encoding", "identity"))
        url = f"{target.upstream}/{path}"
        if request.url.query:
            url += f"?{request.url.query}"

        signin = db.one("SELECT label FROM signins WHERE router_key_id=?", (key_row["id"],))
        account_label = signin["label"] if signin else "subscription"
        t0 = time.time()

        def record(status: int, meter: _UsageMeter | None = None, error: str | None = None) -> None:
            if request.method != "POST" or path.endswith("count_tokens"):
                return
            db.log_request(
                router_key_id=key_row["id"], account_id=None, account_label=account_label,
                provider=target.provider, requested_model=model or None, model=model or None,
                route_reason=f"passthrough ({target.client_name})", endpoint=path, stream=int(streaming),
                prompt_tokens=meter.prompt if meter else 0, completion_tokens=meter.completion if meter else 0,
                cost_usd=0, latency_ms=int((time.time() - t0) * 1000), status=status, error=error,
            )

        try:
            http = client()
            upstream = await http.send(http.build_request(request.method, url, headers=headers, content=body),
                                       stream=True)
        except httpx.HTTPError as exc:
            record(502, error=type(exc).__name__)
            return _error(502, f"Could not reach {target.provider}: {type(exc).__name__}")

        on_usage(key_row["id"], target.provider, upstream.headers)
        meter = _UsageMeter(sse="text/event-stream" in upstream.headers.get("content-type", ""))

        async def relay():
            error = None
            try:
                async for chunk in upstream.aiter_bytes():
                    meter.feed(chunk)
                    yield chunk
            except httpx.HTTPError as exc:
                error = type(exc).__name__
                raise
            finally:
                await upstream.aclose()
                meter.finish()
                record(upstream.status_code, meter, error)

        # status, errors, retry-after and rate-limit headers go back exactly as the provider sent them
        return StreamingResponse(
            relay(), status_code=upstream.status_code,
            headers={k: v for k, v in upstream.headers.items() if k.lower() not in DROP_RESPONSE},
        )

    @app.api_route("/anthropic/{path:path}", methods=["GET", "POST"])
    async def anthropic_passthrough(path: str, request: Request):
        return await forward("anthropic", path, request)

    @app.api_route("/codex/{path:path}", methods=["GET", "POST"])
    async def codex_passthrough(path: str, request: Request):
        return await forward("codex", path, request)
