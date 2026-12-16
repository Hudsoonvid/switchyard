"""Google Gemini native adapter: translates OpenAI chat <-> generateContent.

Native (not Google's OpenAI-compat layer) so it works with BOTH an AI Studio
API key and a "Sign in with Google" OAuth access token.

Translated: system prompts, multi-turn chat, images (data: URLs and http
URLs, fetched and inlined), tools / function calling (incl. tool results),
tool_choice, temperature/top_p/max_tokens/stop/seed/penalties, JSON mode and
JSON schema, reasoning_effort -> thinking budget, streaming, usage.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import secrets
import time
from typing import Any

import httpx

from ..providers import Provider, base_url_for
from .base import SSE_DONE, StreamHandle, UpstreamError, Usage, error_from_response, sse

MAX_REMOTE_IMAGE = 20 * 1024 * 1024
_UNSUPPORTED_SCHEMA_KEYS = {"additionalProperties", "$schema", "$id", "$defs", "definitions", "strict", "examples"}
_FINISH = {
    "STOP": "stop", "MAX_TOKENS": "length", "SAFETY": "content_filter", "RECITATION": "content_filter",
    "BLOCKLIST": "content_filter", "PROHIBITED_CONTENT": "content_filter", "SPII": "content_filter",
    "MALFORMED_FUNCTION_CALL": "stop", "OTHER": "stop",
}
_THINKING = {"minimal": 0, "low": 1024, "medium": 8192, "high": 24576}


def auth_headers(account: dict, creds: dict) -> dict[str, str]:
    h = {"Content-Type": "application/json"}
    if creds.get("kind") == "bearer":
        h["Authorization"] = f"Bearer {creds['token']}"
        project = account.get("meta", {}).get("project_id")
        if project:
            h["x-goog-user-project"] = project
    elif creds.get("token"):
        h["x-goog-api-key"] = creds["token"]
    return h


def _clean_schema(schema: Any) -> Any:
    if isinstance(schema, dict):
        return {k: _clean_schema(v) for k, v in schema.items() if k not in _UNSUPPORTED_SCHEMA_KEYS}
    if isinstance(schema, list):
        return [_clean_schema(v) for v in schema]
    return schema


async def _image_part(url: str, client: httpx.AsyncClient) -> dict:
    if url.startswith("data:"):
        header, _, data = url.partition(",")
        mime = header[5:].split(";")[0] or "image/png"
        return {"inlineData": {"mimeType": mime, "data": data}}
    try:
        r = await client.get(url, follow_redirects=True)
    except httpx.HTTPError as exc:
        raise UpstreamError(400, f"could not fetch image {url}: {exc}") from exc
    if r.status_code >= 400 or len(r.content) > MAX_REMOTE_IMAGE:
        raise UpstreamError(400, f"could not fetch image {url} (status {r.status_code})")
    mime = r.headers.get("content-type", "").split(";")[0] or mimetypes.guess_type(url)[0] or "image/png"
    return {"inlineData": {"mimeType": mime, "data": base64.b64encode(r.content).decode()}}


async def _content_parts(content: Any, client: httpx.AsyncClient) -> list[dict]:
    if content is None:
        return []
    if isinstance(content, str):
        return [{"text": content}] if content else []
    parts: list[dict] = []
    for p in content:
        if not isinstance(p, dict):
            continue
        t = p.get("type")
        if t in ("text", "input_text"):
            parts.append({"text": p.get("text", "")})
        elif t == "image_url":
            iu = p.get("image_url")
            url = iu.get("url") if isinstance(iu, dict) else iu
            if url:
                parts.append(await _image_part(url, client))
        elif t == "input_audio":
            a = p.get("input_audio") or {}
            parts.append({"inlineData": {"mimeType": f"audio/{a.get('format', 'wav')}", "data": a.get("data", "")}})
    return parts


async def to_gemini(body: dict, client: httpx.AsyncClient) -> dict:
    system_parts: list[dict] = []
    contents: list[dict] = []
    names_by_call_id: dict[str, str] = {}

    for m in body.get("messages", []):
        role = m.get("role")
        if role in ("system", "developer"):
            system_parts.extend(await _content_parts(m.get("content"), client))
        elif role == "user":
            contents.append({"role": "user", "parts": await _content_parts(m.get("content"), client) or [{"text": ""}]})
        elif role == "assistant":
            parts = await _content_parts(m.get("content"), client)
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function", {})
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {"_raw": fn.get("arguments")}
                names_by_call_id[tc.get("id", "")] = fn.get("name", "tool")
                parts.append({"functionCall": {"name": fn.get("name", "tool"), "args": args}})
            contents.append({"role": "model", "parts": parts or [{"text": ""}]})
        elif role == "tool":
            name = m.get("name") or names_by_call_id.get(m.get("tool_call_id", ""), "tool")
            raw = m.get("content")
            if isinstance(raw, list):
                raw = "".join(p.get("text", "") for p in raw if isinstance(p, dict))
            try:
                resp = json.loads(raw) if isinstance(raw, str) else raw
            except json.JSONDecodeError:
                resp = raw
            if not isinstance(resp, dict):
                resp = {"result": resp}
            part = {"functionResponse": {"name": name, "response": resp}}
            last = contents[-1] if contents else None
            if last and last["role"] == "user" and all("functionResponse" in p for p in last["parts"]):
                last["parts"].append(part)
            else:
                contents.append({"role": "user", "parts": [part]})

    req: dict[str, Any] = {"contents": contents}
    if system_parts:
        req["systemInstruction"] = {"parts": system_parts}

    gen: dict[str, Any] = {}
    if body.get("temperature") is not None:
        gen["temperature"] = body["temperature"]
    if body.get("top_p") is not None:
        gen["topP"] = body["top_p"]
    max_tokens = body.get("max_completion_tokens") or body.get("max_tokens")
    if max_tokens:
        gen["maxOutputTokens"] = max_tokens
    stop = body.get("stop")
    if stop:
        gen["stopSequences"] = [stop] if isinstance(stop, str) else list(stop)[:5]
    if body.get("n"):
        gen["candidateCount"] = body["n"]
    for src, dst in (("presence_penalty", "presencePenalty"), ("frequency_penalty", "frequencyPenalty"), ("seed", "seed")):
        if body.get(src) is not None:
            gen[dst] = body[src]
    rf = body.get("response_format") or {}
    if rf.get("type") == "json_object":
        gen["responseMimeType"] = "application/json"
    elif rf.get("type") == "json_schema":
        gen["responseMimeType"] = "application/json"
        schema = (rf.get("json_schema") or {}).get("schema")
        if schema:
            gen["responseSchema"] = _clean_schema(schema)
    effort = body.get("reasoning_effort")
    if effort in _THINKING:
        gen["thinkingConfig"] = {"thinkingBudget": _THINKING[effort]}
    if gen:
        req["generationConfig"] = gen

    tools = body.get("tools") or []
    decls = []
    for t in tools:
        if t.get("type") == "function":
            fn = t.get("function", {})
            d = {"name": fn.get("name"), "description": fn.get("description", "")}
            if fn.get("parameters"):
                d["parameters"] = _clean_schema(fn["parameters"])
            decls.append(d)
    if decls:
        req["tools"] = [{"functionDeclarations": decls}]
        tc = body.get("tool_choice")
        mode = None
        if tc == "none":
            mode = {"mode": "NONE"}
        elif tc == "required":
            mode = {"mode": "ANY"}
        elif tc == "auto":
            mode = {"mode": "AUTO"}
        elif isinstance(tc, dict) and tc.get("function", {}).get("name"):
            mode = {"mode": "ANY", "allowedFunctionNames": [tc["function"]["name"]]}
        if mode:
            req["toolConfig"] = {"functionCallingConfig": mode}
    return req


def _usage(meta: dict | None) -> Usage:
    meta = meta or {}
    return Usage(
        prompt_tokens=int(meta.get("promptTokenCount") or 0),
        completion_tokens=int(meta.get("candidatesTokenCount") or 0) + int(meta.get("thoughtsTokenCount") or 0),
    )


def _candidate_message(cand: dict) -> tuple[dict, str | None]:
    text_parts, reasoning_parts, tool_calls = [], [], []
    for p in (cand.get("content") or {}).get("parts", []) or []:
        if "functionCall" in p:
            fc = p["functionCall"]
            tool_calls.append({
                "id": "call_" + secrets.token_hex(8), "type": "function",
                "function": {"name": fc.get("name"), "arguments": json.dumps(fc.get("args") or {})},
            })
        elif p.get("thought"):
            reasoning_parts.append(p.get("text", ""))
        elif "text" in p:
            text_parts.append(p["text"])
    msg: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or (None if tool_calls else "")}
    if reasoning_parts:
        msg["reasoning"] = "".join(reasoning_parts)
    if tool_calls:
        msg["tool_calls"] = tool_calls
    reason = cand.get("finishReason")
    finish = "tool_calls" if tool_calls else (_FINISH.get(reason, "stop") if reason else None)
    return msg, finish


def from_gemini(data: dict, model: str) -> dict:
    if not data.get("candidates") and data.get("promptFeedback", {}).get("blockReason"):
        raise UpstreamError(400, f"Gemini blocked the prompt: {data['promptFeedback']['blockReason']}")
    choices = []
    for i, cand in enumerate(data.get("candidates", [])):
        msg, finish = _candidate_message(cand)
        choices.append({"index": i, "message": msg, "finish_reason": finish or "stop"})
    u = _usage(data.get("usageMetadata"))
    return {
        "id": "chatcmpl-" + (data.get("responseId") or secrets.token_hex(12)),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": choices,
        "usage": {"prompt_tokens": u.prompt_tokens, "completion_tokens": u.completion_tokens,
                  "total_tokens": u.prompt_tokens + u.completion_tokens},
    }


class GeminiAdapter:
    def __init__(self, prov: Provider):
        self.prov = prov

    def _model_url(self, account: dict, model: str, method: str) -> str:
        name = model if model.startswith(("models/", "tunedModels/")) else f"models/{model}"
        return f"{base_url_for(account)}/{name}:{method}"

    async def chat(self, client, account, creds, model, body):
        req = await to_gemini(body, client)
        try:
            resp = await client.post(self._model_url(account, model, "generateContent"),
                                     headers=auth_headers(account, creds), json=req)
        except httpx.TimeoutException as exc:
            raise UpstreamError(0, "timeout talking to Gemini") from exc
        except httpx.HTTPError as exc:
            raise UpstreamError(0, f"network error talking to Gemini: {exc}") from exc
        if resp.status_code >= 400:
            raise error_from_response(resp, resp.content)
        data = resp.json()
        out = from_gemini(data, model)
        return out, _usage(data.get("usageMetadata"))

    async def chat_stream(self, client, account, creds, model, body) -> StreamHandle:
        req_body = await to_gemini(body, client)
        url = self._model_url(account, model, "streamGenerateContent") + "?alt=sse"
        req = client.build_request("POST", url, headers=auth_headers(account, creds), json=req_body)
        try:
            resp = await client.send(req, stream=True)
        except httpx.TimeoutException as exc:
            raise UpstreamError(0, "timeout talking to Gemini") from exc
        except httpx.HTTPError as exc:
            raise UpstreamError(0, f"network error talking to Gemini: {exc}") from exc
        if resp.status_code >= 400:
            raw = await resp.aread()
            await resp.aclose()
            raise error_from_response(resp, raw)

        cid = "chatcmpl-" + secrets.token_hex(12)
        created = int(time.time())
        handle = StreamHandle(iterator_factory=None, close=resp.aclose)  # type: ignore[arg-type]

        def chunk(delta: dict, finish: str | None = None, index: int = 0) -> dict:
            return {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                    "choices": [{"index": index, "delta": delta, "finish_reason": finish}]}

        async def iterate():
            yield sse(chunk({"role": "assistant", "content": ""}))
            tool_index = 0
            finished = False
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                try:
                    data = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    continue
                if data.get("usageMetadata"):
                    handle.usage = _usage(data["usageMetadata"])
                for cand in data.get("candidates", []):
                    idx = cand.get("index", 0)
                    saw_tool = False
                    for p in (cand.get("content") or {}).get("parts", []) or []:
                        if handle.first_token_at is None:
                            handle.first_token_at = time.time()
                        if "functionCall" in p:
                            saw_tool = True
                            fc = p["functionCall"]
                            yield sse(chunk({"tool_calls": [{
                                "index": tool_index, "id": "call_" + secrets.token_hex(8), "type": "function",
                                "function": {"name": fc.get("name"), "arguments": json.dumps(fc.get("args") or {})},
                            }]}, index=idx))
                            tool_index += 1
                        elif p.get("thought"):
                            yield sse(chunk({"reasoning": p.get("text", "")}, index=idx))
                        elif "text" in p:
                            handle.text_chars += len(p["text"])
                            yield sse(chunk({"content": p["text"]}, index=idx))
                    if cand.get("finishReason"):
                        finished = True
                        reason = "tool_calls" if (saw_tool or tool_index) else _FINISH.get(cand["finishReason"], "stop")
                        yield sse(chunk({}, reason, index=idx))
            if not finished:
                yield sse(chunk({}, "stop"))
            u = handle.usage
            yield sse({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                       "choices": [], "usage": {"prompt_tokens": u.prompt_tokens,
                                                "completion_tokens": u.completion_tokens,
                                                "total_tokens": u.prompt_tokens + u.completion_tokens}})
            yield SSE_DONE

        handle.iterator_factory = iterate
        return handle

    async def embeddings(self, client, account, creds, model, body):
        inputs = body.get("input")
        if isinstance(inputs, str):
            inputs = [inputs]
        name = model if model.startswith("models/") else f"models/{model}"
        req = {"requests": [{"model": name, "content": {"parts": [{"text": t}]}} for t in inputs or []]}
        resp = await client.post(self._model_url(account, model, "batchEmbedContents"),
                                 headers=auth_headers(account, creds), json=req)
        if resp.status_code >= 400:
            raise error_from_response(resp, resp.content)
        embs = resp.json().get("embeddings", [])
        data = [{"object": "embedding", "index": i, "embedding": e.get("values", [])} for i, e in enumerate(embs)]
        chars = sum(len(t) for t in inputs or [])
        return {"object": "list", "data": data, "model": model,
                "usage": {"prompt_tokens": chars // 4, "total_tokens": chars // 4}}, Usage(prompt_tokens=chars // 4)

    async def list_models(self, client, account, creds):
        out: list[tuple[str, int | None]] = []
        page = None
        for _ in range(10):
            params = {"pageSize": 1000}
            if page:
                params["pageToken"] = page
            resp = await client.get(f"{base_url_for(account)}/models", headers=auth_headers(account, creds),
                                    params=params)
            if resp.status_code >= 400:
                raise error_from_response(resp, resp.content)
            data = resp.json()
            for m in data.get("models", []):
                methods = m.get("supportedGenerationMethods") or []
                if "generateContent" in methods or "embedContent" in methods:
                    out.append((m["name"].removeprefix("models/"), m.get("inputTokenLimit")))
            page = data.get("nextPageToken")
            if not page:
                break
        return out
