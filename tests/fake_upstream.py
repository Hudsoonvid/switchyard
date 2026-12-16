"""A fake internet: every provider Switchyard talks to, answered locally. No real calls, no money spent."""

from __future__ import annotations

import json
import urllib.parse

import httpx

CALLS: list[dict] = []
BEHAVIOUR: dict[str, str] = {}   # token -> "429" | "402" | "401" | "500" | "ok"


def _chat_payload(model: str, text: str, cost: float | None = None) -> dict:
    usage = {"prompt_tokens": 12, "completion_tokens": 7, "total_tokens": 19}
    if cost is not None:
        usage["cost"] = cost
    return {"id": "chatcmpl-x", "object": "chat.completion", "created": 1, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": usage}


def _sse(objs: list) -> bytes:
    out = b""
    for o in objs:
        out += b"data: " + (o if isinstance(o, bytes) else json.dumps(o).encode()) + b"\n\n"
    return out


def _token(request: httpx.Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:]
    return request.headers.get("x-goog-api-key") or request.headers.get("x-api-key") or ""


def handler(request: httpx.Request) -> httpx.Response:
    url = request.url
    host, path = url.host, url.path
    body = {}
    if request.content:
        try:
            body = json.loads(request.content)
        except (json.JSONDecodeError, UnicodeDecodeError):
            body = dict(urllib.parse.parse_qsl(request.content.decode()))
    tok = _token(request)
    CALLS.append({"host": host, "path": path, "token": tok, "body": body, "headers": dict(request.headers)})

    behaviour = BEHAVIOUR.get(tok, "ok")
    if behaviour != "ok" and path.endswith(("chat/completions", ":generateContent", ":streamGenerateContent")):
        code = int(behaviour)
        return httpx.Response(code, json={"error": {"message": f"fake {code}", "code": code}})

    # ---------------- OpenRouter OAuth
    if host == "openrouter.ai" and path == "/api/v1/auth/keys":
        if body.get("code") == "good-code" and body.get("code_verifier"):
            return httpx.Response(200, json={"key": "sk-or-from-oauth"})
        return httpx.Response(403, json={"error": {"message": "bad code"}})
    if host == "openrouter.ai" and path == "/api/v1/key":
        return httpx.Response(200, json={"data": {"label": "Hudson OR", "limit": None}})

    # ---------------- HF OAuth
    if host == "huggingface.co" and path == "/oauth/token":
        if body.get("grant_type") == "authorization_code":
            return httpx.Response(200, json={"access_token": "hf-access-1", "refresh_token": "hf-refresh",
                                             "expires_in": 3600, "scope": "openid profile inference-api"})
        if body.get("grant_type") == "refresh_token":
            return httpx.Response(200, json={"access_token": "hf-access-2", "expires_in": 3600})
    if host == "huggingface.co" and path == "/oauth/userinfo":
        return httpx.Response(200, json={"preferred_username": "hudson"})

    # ---------------- Google OAuth
    if host == "oauth2.googleapis.com" and path == "/token":
        return httpx.Response(200, json={"access_token": "ya29.fake", "refresh_token": "g-refresh",
                                         "expires_in": 3600})
    if host == "openidconnect.googleapis.com":
        return httpx.Response(200, json={"email": "me@example.com"})

    # ---------------- Gemini native
    if host == "generativelanguage.googleapis.com":
        if path.endswith("/models"):
            return httpx.Response(200, json={"models": [
                {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"],
                 "inputTokenLimit": 1048576},
                {"name": "models/gemini-2.5-pro", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-2.5-flash-preview-tts", "supportedGenerationMethods": ["generateContent"]},
            ]})
        if path.endswith(":generateContent"):
            wants_tool = bool(body.get("tools"))
            parts = ([{"functionCall": {"name": "get_weather", "args": {"city": "Fullerton"}}}] if wants_tool
                     else [{"text": "hello from gemini"}])
            return httpx.Response(200, json={
                "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP", "index": 0}],
                "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 4, "thoughtsTokenCount": 2}})
        if path.endswith(":streamGenerateContent"):
            data = _sse([
                {"candidates": [{"content": {"parts": [{"text": "hel"}]}, "index": 0}]},
                {"candidates": [{"content": {"parts": [{"text": "lo"}]}, "finishReason": "STOP", "index": 0}],
                 "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2}},
            ])
            return httpx.Response(200, content=data, headers={"content-type": "text/event-stream"})

    # ---------------- OpenAI-compatible family
    if path.endswith("/models"):
        models = {
            "api.openai.com": ["gpt-5", "gpt-5-mini", "gpt-5-nano", "text-embedding-3-small", "gpt-4o-realtime-preview"],
            "api.anthropic.com": ["claude-sonnet-4-5", "claude-haiku-4-5", "claude-opus-4-1"],
            "openrouter.ai": ["anthropic/claude-sonnet-4.5", "openai/gpt-5", "google/gemini-2.5-flash"],
            "router.huggingface.co": ["meta-llama/Llama-3.1-8B-Instruct"],
        }.get(host, ["some-model"])
        return httpx.Response(200, json={"object": "list", "data": [{"id": m} for m in models]})
    if path.endswith("/embeddings"):
        return httpx.Response(200, json={"object": "list", "data": [{"object": "embedding", "index": 0,
                                                                     "embedding": [0.1, 0.2]}],
                                         "usage": {"prompt_tokens": 3, "total_tokens": 3}})
    if path.endswith("/chat/completions"):
        model = body.get("model", "?")
        cost = 0.00042 if host == "openrouter.ai" else None
        if body.get("stream"):
            chunks = [
                {"id": "c", "object": "chat.completion.chunk", "model": model,
                 "choices": [{"index": 0, "delta": {"role": "assistant", "content": "str"}}]},
                {"id": "c", "object": "chat.completion.chunk", "model": model,
                 "choices": [{"index": 0, "delta": {"content": "eamed"}, "finish_reason": "stop"}]},
            ]
            if (body.get("stream_options") or {}).get("include_usage"):
                chunks.append({"id": "c", "object": "chat.completion.chunk", "model": model, "choices": [],
                               "usage": {"prompt_tokens": 20, "completion_tokens": 2}})
            chunks.append(b"[DONE]")
            return httpx.Response(200, content=_sse(chunks), headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=_chat_payload(model, f"hi from {host} via {tok}", cost))

    return httpx.Response(404, json={"error": {"message": f"fake upstream has no route for {host}{path}"}})


def transport() -> httpx.MockTransport:
    return httpx.MockTransport(handler)
