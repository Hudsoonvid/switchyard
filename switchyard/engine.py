"""The engine: run a request through the route plan with fallbacks, refresh
tokens when they expire, cool down accounts that fail, and log usage."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator

import httpx

from .adapters import StreamHandle, UpstreamError, Usage, adapter_for
from .db import Database
from .oauth import OAuthError, OAuthManager
from .pricing import estimate_cost, estimate_tokens
from .router import Attempt, RouteError, RoutePlan, Router

log = logging.getLogger("switchyard")

TOKEN_AUTH = ("oauth_hf", "oauth_google")


def _context_problem(err: UpstreamError) -> bool:
    m = err.message.lower()
    return err.status in (400, 413, 422) and any(
        s in m for s in ("context length", "context window", "too long", "maximum context", "too many tokens",
                         "prompt is too long", "input is too long", "token limit"))


def _skip_problem(err: UpstreamError) -> bool:
    """Errors that mean 'this account/model can't do it' but the request itself is fine."""
    m = err.message.lower()
    return err.status == 404 or (err.status in (400, 403) and ("model" in m and ("not found" in m or "does not exist"
                                  in m or "not available" in m or "no access" in m or "not supported" in m)))


def _prompt_text(body: dict) -> str:
    parts = []
    for m in body.get("messages") or []:
        c = m.get("content")
        if isinstance(c, str):
            parts.append(c)
        elif isinstance(c, list):
            parts.extend(p.get("text", "") for p in c if isinstance(p, dict))
    if isinstance(body.get("input"), str):
        parts.append(body["input"])
    elif isinstance(body.get("input"), list):
        parts.extend(x for x in body["input"] if isinstance(x, str))
    return "\n".join(parts)


@dataclass
class Result:
    data: dict | None
    stream: AsyncIterator[bytes] | None
    attempt: Attempt
    plan: RoutePlan
    attempts_used: int

    def headers(self) -> dict[str, str]:
        a = self.attempt
        return {
            "x-switchyard-account": a.account["label"],
            "x-switchyard-provider": a.account["provider"],
            "x-switchyard-model": a.model,
            "x-switchyard-route": self.plan.reason[:200].encode("ascii", "replace").decode(),
            "x-switchyard-attempts": str(self.attempts_used),
        }


class AllFailed(Exception):
    def __init__(self, status: int, message: str, errors: list[dict]):
        super().__init__(message)
        self.status = status
        self.message = message
        self.errors = errors


class Engine:
    def __init__(self, db: Database, router: Router, oauth: OAuthManager, client: httpx.AsyncClient,
                 log_prompts: bool = False):
        self.db = db
        self.router = router
        self.oauth = oauth
        self.client = client
        self.log_prompts = log_prompts

    def _price_overrides(self) -> list:
        return self.db.get_setting("price_overrides", []) or []

    def _record(self, *, key_row: dict | None, attempt: Attempt | None, plan: RoutePlan, endpoint: str,
                stream: bool, usage: Usage, latency_ms: int, ttft_ms: int | None, status: int, attempts: int,
                error: str | None, body: dict) -> None:
        cost, exact = 0.0, False
        if attempt is not None:
            if usage.cost_usd is not None:
                cost, exact = usage.cost_usd, True
            else:
                cost = estimate_cost(attempt.model, usage.prompt_tokens, usage.completion_tokens,
                                     self._price_overrides())
        self.db.log_request(
            router_key_id=(key_row or {}).get("id"),
            account_id=attempt.account["id"] if attempt else None,
            account_label=attempt.account["label"] if attempt else None,
            provider=attempt.account["provider"] if attempt else None,
            requested_model=plan.requested,
            model=attempt.model if attempt else None,
            route_reason=plan.reason,
            endpoint=endpoint,
            stream=int(stream),
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            cost_usd=cost,
            cost_exact=int(exact),
            latency_ms=latency_ms,
            ttft_ms=ttft_ms,
            status=status,
            attempts=attempts,
            error=error,
            prompt_preview=_prompt_text(body)[:300] if self.log_prompts else None,
        )
        if key_row and key_row.get("id"):
            self.db.execute("UPDATE router_keys SET last_used_at=? WHERE id=?", (time.time(), key_row["id"]))

    async def run(self, body: dict, key_row: dict | None, *, endpoint: str = "chat") -> Result:
        stream = bool(body.get("stream")) and endpoint == "chat"
        requested = body.get("model") or "auto"
        started = time.time()
        try:
            plan = self.router.plan(requested, body, key_row)
        except RouteError as e:
            self._record(key_row=key_row, attempt=None, plan=RoutePlan(requested=requested, reason="no route"),
                         endpoint=endpoint, stream=stream, usage=Usage(), latency_ms=0, ttft_ms=None,
                         status=e.status, attempts=0, error=e.message, body=body)
            raise

        errors: list[dict] = []
        for n, att in enumerate(plan.attempts, 1):
            acc = att.account
            adapter = adapter_for(acc["provider"])
            for auth_try in range(2):
                t0 = time.time()
                try:
                    creds = await self.oauth.credentials(acc, self.client, force_refresh=auth_try == 1)
                    if endpoint == "embeddings":
                        data, usage = await adapter.embeddings(self.client, acc, creds, att.model, body)
                    elif stream:
                        handle = await adapter.chat_stream(self.client, acc, creds, att.model, body)
                        return Result(None, self._wrap_stream(handle, att, plan, key_row, body, n, t0),
                                      att, plan, n)
                    else:
                        data, usage = await adapter.chat(self.client, acc, creds, att.model, body)
                except OAuthError as e:
                    errors.append({"account": acc["label"], "model": att.model, "status": 401, "error": str(e)})
                    self.router.mark_failure(acc, str(e), 600)
                    break
                except UpstreamError as e:
                    if e.auth_problem and acc["auth_type"] in TOKEN_AUTH and auth_try == 0:
                        continue  # refresh the token and try the same account once more
                    errors.append({"account": acc["label"], "model": att.model, "status": e.status,
                                   "error": e.message[:300]})
                    if _skip_problem(e) or _context_problem(e):
                        break  # no cooldown, just try the next option
                    if not e.retryable:
                        self._record(key_row=key_row, attempt=att, plan=plan, endpoint=endpoint, stream=stream,
                                     usage=Usage(), latency_ms=int((time.time() - started) * 1000), ttft_ms=None,
                                     status=e.status, attempts=n, error=e.message[:500], body=body)
                        raise AllFailed(e.status, e.message, errors) from e
                    self.router.mark_failure(acc, f"{e.status}: {e.message}", e.cooldown_seconds())
                    log.warning("attempt %s failed on %s/%s: %s %s", n, acc["label"], att.model, e.status, e.message[:120])
                    break
                else:
                    latency = int((time.time() - t0) * 1000)
                    self.router.mark_success(acc, latency)
                    if usage.prompt_tokens == 0 and usage.completion_tokens == 0:
                        usage = Usage(prompt_tokens=estimate_tokens(_prompt_text(body)),
                                      completion_tokens=estimate_tokens(json.dumps(data.get("choices", ""))),
                                      cost_usd=usage.cost_usd, estimated=True)
                    data.setdefault("model", att.model)
                    self._record(key_row=key_row, attempt=att, plan=plan, endpoint=endpoint, stream=False,
                                 usage=usage, latency_ms=int((time.time() - started) * 1000), ttft_ms=None,
                                 status=200, attempts=n, error=None, body=body)
                    return Result(data, None, att, plan, n)

        msg = "Every account/model in the route failed."
        status = 502
        if errors and all(e["status"] == 429 for e in errors):
            status, msg = 429, "All your accounts are rate limited right now."
        elif errors and all(e["status"] == 402 for e in errors):
            status, msg = 402, "All your accounts are out of credit."
        self._record(key_row=key_row, attempt=None, plan=plan, endpoint=endpoint, stream=stream, usage=Usage(),
                     latency_ms=int((time.time() - started) * 1000), ttft_ms=None, status=status,
                     attempts=len(plan.attempts), error=json.dumps(errors)[:1000], body=body)
        raise AllFailed(status, msg, errors)

    async def _wrap_stream(self, handle: StreamHandle, att: Attempt, plan: RoutePlan, key_row: dict | None,
                           body: dict, attempts: int, t0: float) -> AsyncIterator[bytes]:
        status, error = 200, None
        try:
            async for chunk in handle.chunks():
                yield chunk
        except Exception as exc:  # client hung up or upstream died mid-stream
            status, error = 499, str(exc)[:300]
            raise
        finally:
            usage = handle.usage
            if usage.prompt_tokens == 0 and usage.completion_tokens == 0:
                usage = Usage(prompt_tokens=estimate_tokens(_prompt_text(body)),
                              completion_tokens=max(1, handle.text_chars // 4), estimated=True)
            latency = int((time.time() - t0) * 1000)
            ttft = int((handle.first_token_at - t0) * 1000) if handle.first_token_at else None
            if status == 200:
                self.router.mark_success(att.account, ttft or latency)
            self._record(key_row=key_row, attempt=att, plan=plan, endpoint="chat", stream=True, usage=usage,
                         latency_ms=latency, ttft_ms=ttft, status=status, attempts=attempts, error=error, body=body)

    # ------------------------------------------------------------ discovery
    async def refresh_models(self, account: dict) -> int:
        adapter = adapter_for(account["provider"])
        creds = await self.oauth.credentials(account, self.client)
        models = await adapter.list_models(self.client, account, creds)
        self.db.replace_models(account["id"], models)
        return len(models)
