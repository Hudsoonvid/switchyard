"""Adapter for every provider that speaks the OpenAI Chat Completions API.

That covers OpenAI, OpenRouter, Hugging Face Inference Providers, Anthropic's
OpenAI-compatible endpoint, Groq, Mistral, xAI, DeepSeek, Together, Fireworks,
Cerebras, Ollama and anything else you point it at.
"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx

from ..providers import Provider, base_url_for
from .base import StreamHandle, UpstreamError, Usage, error_from_response


def build_headers(prov: Provider, account: dict, creds: dict) -> dict[str, str]:
    headers = {"Content-Type": "application/json", **prov.extra_headers}
    headers.update(account.get("meta", {}).get("headers", {}) or {})
    token = creds.get("token")
    if creds.get("kind") != "none" and token:
        headers["Authorization"] = f"Bearer {token}"
        if prov.key_header == "x-api-key":
            headers["x-api-key"] = token
    return headers


def _prepare_body(prov: Provider, model: str, body: dict, stream: bool) -> dict:
    out = {k: v for k, v in body.items() if not k.startswith("x_switchyard")}
    out["model"] = model
    if stream:
        out["stream"] = True
        if prov.stream_usage:
            opts = dict(out.get("stream_options") or {})
            opts["include_usage"] = True
            out["stream_options"] = opts
    else:
        out.pop("stream", None)
        out.pop("stream_options", None)
    if prov.id == "openrouter":
        out.setdefault("usage", {"include": True})  # exact cost accounting
    return out


def _usage_from(obj: dict) -> Usage | None:
    u = obj.get("usage")
    if not isinstance(u, dict):
        return None
    cost = u.get("cost")
    return Usage(
        prompt_tokens=int(u.get("prompt_tokens") or u.get("input_tokens") or 0),
        completion_tokens=int(u.get("completion_tokens") or u.get("output_tokens") or 0),
        cost_usd=float(cost) if isinstance(cost, (int, float)) else None,
    )


class OpenAICompatAdapter:
    def __init__(self, prov: Provider):
        self.prov = prov

    async def chat(self, client: httpx.AsyncClient, account: dict, creds: dict, model: str, body: dict
                   ) -> tuple[dict, Usage]:
        url = f"{base_url_for(account)}/chat/completions"
        try:
            resp = await client.post(url, headers=build_headers(self.prov, account, creds),
                                     json=_prepare_body(self.prov, model, body, stream=False))
        except httpx.TimeoutException as exc:
            raise UpstreamError(0, f"timeout talking to {self.prov.name}") from exc
        except httpx.HTTPError as exc:
            raise UpstreamError(0, f"network error talking to {self.prov.name}: {exc}") from exc
        if resp.status_code >= 400:
            raise error_from_response(resp, resp.content)
        try:
            data = resp.json()
        except json.JSONDecodeError as exc:
            raise UpstreamError(502, f"{self.prov.name} returned something that is not JSON") from exc
        if isinstance(data, dict) and data.get("error") and not data.get("choices"):
            err = data["error"]
            code = int(err.get("code") or 502) if isinstance(err, dict) and str(err.get("code", "")).isdigit() else 502
            raise UpstreamError(code, str(err.get("message") if isinstance(err, dict) else err))
        usage = _usage_from(data) or Usage(estimated=True)
        return data, usage

    async def chat_stream(self, client: httpx.AsyncClient, account: dict, creds: dict, model: str, body: dict
                          ) -> StreamHandle:
        url = f"{base_url_for(account)}/chat/completions"
        req = client.build_request("POST", url, headers=build_headers(self.prov, account, creds),
                                   json=_prepare_body(self.prov, model, body, stream=True))
        try:
            resp = await client.send(req, stream=True)
        except httpx.TimeoutException as exc:
            raise UpstreamError(0, f"timeout talking to {self.prov.name}") from exc
        except httpx.HTTPError as exc:
            raise UpstreamError(0, f"network error talking to {self.prov.name}: {exc}") from exc
        if resp.status_code >= 400:
            raw = await resp.aread()
            await resp.aclose()
            raise error_from_response(resp, raw)

        handle = StreamHandle(iterator_factory=lambda: _empty(), close=resp.aclose)

        async def iterate():
            saw_done = False
            async for line in resp.aiter_lines():
                if line.startswith("data:"):
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        saw_done = True
                    else:
                        try:
                            obj = json.loads(payload)
                        except json.JSONDecodeError:
                            obj = None
                        if isinstance(obj, dict):
                            u = _usage_from(obj)
                            if u and (u.prompt_tokens or u.completion_tokens):
                                handle.usage = u
                            for ch in obj.get("choices") or []:
                                delta = ch.get("delta") or {}
                                piece = (delta.get("content") or "") + (delta.get("reasoning") or "")
                                if piece or delta.get("tool_calls"):
                                    if handle.first_token_at is None:
                                        handle.first_token_at = time.time()
                                    handle.text_chars += len(piece)
                yield (line + "\n").encode()
            if not saw_done:
                yield b"\ndata: [DONE]\n\n"

        handle.iterator_factory = iterate
        return handle

    async def embeddings(self, client: httpx.AsyncClient, account: dict, creds: dict, model: str, body: dict
                         ) -> tuple[dict, Usage]:
        url = f"{base_url_for(account)}/embeddings"
        payload = dict(body, model=model)
        try:
            resp = await client.post(url, headers=build_headers(self.prov, account, creds), json=payload)
        except httpx.HTTPError as exc:
            raise UpstreamError(0, f"network error talking to {self.prov.name}: {exc}") from exc
        if resp.status_code >= 400:
            raise error_from_response(resp, resp.content)
        data = resp.json()
        u = data.get("usage") or {}
        return data, Usage(prompt_tokens=int(u.get("prompt_tokens") or 0))

    async def list_models(self, client: httpx.AsyncClient, account: dict, creds: dict) -> list[tuple[str, int | None]]:
        url = f"{base_url_for(account)}/models"
        resp = await client.get(url, headers=build_headers(self.prov, account, creds))
        if resp.status_code >= 400:
            raise error_from_response(resp, resp.content)
        data: Any = resp.json()
        items = data.get("data", data.get("models", [])) if isinstance(data, dict) else data
        out: list[tuple[str, int | None]] = []
        for item in items or []:
            if isinstance(item, str):
                out.append((item, None))
            elif isinstance(item, dict) and item.get("id"):
                ctx = item.get("context_length") or item.get("context_window") or item.get("max_model_len")
                out.append((str(item["id"]), int(ctx) if isinstance(ctx, (int, float)) else None))
        return out


async def _empty():
    if False:  # pragma: no cover
        yield b""
