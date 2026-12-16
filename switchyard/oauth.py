"""Sign-in flows (OAuth 2.0 + PKCE) and credential refresh.

Only flows the providers OFFICIALLY offer to third-party apps are here:

* OpenRouter   https://openrouter.ai/docs/guides/overview/auth/oauth
               You sign in on openrouter.ai, approve, and OpenRouter issues a
               normal API key to this app. Nothing to register first.
* Hugging Face https://huggingface.co/docs/hub/oauth
               Create a (free) OAuth app on huggingface.co once, with scope
               `inference-api`. Tokens refresh automatically.
* Google       https://ai.google.dev/gemini-api/docs/oauth
               Create an OAuth client in Google Cloud once (Desktop app type
               for localhost). Tokens refresh automatically.

Not here on purpose: Claude.ai / ChatGPT consumer logins. Their terms forbid
third-party apps using them like this, so those providers are API key only.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any

import httpx

from .config import Settings
from .crypto import SecretBox
from .db import Database

STATE_TTL = 15 * 60

OPENROUTER_AUTH = "https://openrouter.ai/auth"
OPENROUTER_EXCHANGE = "https://openrouter.ai/api/v1/auth/keys"
OPENROUTER_KEYINFO = "https://openrouter.ai/api/v1/key"

HF_AUTHORIZE = "https://huggingface.co/oauth/authorize"
HF_TOKEN = "https://huggingface.co/oauth/token"
HF_USERINFO = "https://huggingface.co/oauth/userinfo"
HF_SCOPES = "openid profile inference-api"

GOOGLE_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO = "https://openidconnect.googleapis.com/v1/userinfo"
GOOGLE_SCOPES = (
    "openid email "
    "https://www.googleapis.com/auth/cloud-platform "
    "https://www.googleapis.com/auth/generative-language.retriever"
)

SIGN_IN_PROVIDERS = {"openrouter": "oauth_openrouter", "huggingface": "oauth_hf", "google": "oauth_google"}


class OAuthError(Exception):
    pass


def pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


@dataclass
class StartResult:
    auth_url: str
    state: str
    headless: bool = False


class OAuthManager:
    def __init__(self, db: Database, box: SecretBox, settings: Settings):
        self.db = db
        self.box = box
        self.settings = settings
        self._refresh_locks: dict[int, asyncio.Lock] = {}

    # ------------------------------------------------------------ client ids
    def client_config(self, provider: str) -> dict[str, str]:
        saved = (self.db.get_setting("oauth_clients", {}) or {}).get(provider, {})
        if provider == "huggingface":
            return {
                "client_id": saved.get("client_id") or self.settings.hf_client_id,
                "client_secret": saved.get("client_secret") or self.settings.hf_client_secret,
            }
        if provider == "google":
            return {
                "client_id": saved.get("client_id") or self.settings.google_client_id,
                "client_secret": saved.get("client_secret") or self.settings.google_client_secret,
            }
        return {}

    def set_client_config(self, provider: str, client_id: str, client_secret: str = "") -> None:
        all_clients = self.db.get_setting("oauth_clients", {}) or {}
        all_clients[provider] = {"client_id": client_id.strip(), "client_secret": client_secret.strip()}
        self.db.set_setting("oauth_clients", all_clients)

    def sign_in_ready(self) -> dict[str, bool]:
        return {
            "openrouter": True,
            "huggingface": bool(self.client_config("huggingface")["client_id"]),
            "google": bool(self.client_config("google")["client_id"]),
        }

    # ----------------------------------------------------------------- start
    def start(self, provider: str, redirect_uri: str | None, payload: dict[str, Any]) -> StartResult:
        if provider not in SIGN_IN_PROVIDERS:
            raise OAuthError(f"{provider} has no official third-party sign-in flow. Add an API key instead.")
        self._gc_states()
        verifier, challenge = pkce_pair()
        state = secrets.token_urlsafe(24)
        headless = redirect_uri is None
        self.db.execute(
            "INSERT INTO oauth_states(state,provider,verifier,redirect_uri,payload,created_at) VALUES(?,?,?,?,?,?)",
            (state, provider, verifier, redirect_uri, json.dumps(payload), time.time()),
        )
        common = {"state": state, "code_challenge": challenge, "code_challenge_method": "S256"}

        if provider == "openrouter":
            params = dict(common, key_label=f"Switchyard · {payload.get('label') or 'router'}")
            if redirect_uri:
                params["callback_url"] = redirect_uri
            return StartResult(f"{OPENROUTER_AUTH}?{urllib.parse.urlencode(params)}", state, headless)

        if headless:
            raise OAuthError("Headless sign-in is only supported for OpenRouter.")

        cfg = self.client_config(provider)
        if not cfg.get("client_id"):
            raise OAuthError(
                f"Set up your {provider} OAuth client first (Accounts -> Sign-in setup). See README section "
                f"'Sign in with {'Hugging Face' if provider == 'huggingface' else 'Google'}'."
            )
        if provider == "huggingface":
            params = dict(common, client_id=cfg["client_id"], redirect_uri=redirect_uri,
                          response_type="code", scope=HF_SCOPES)
            return StartResult(f"{HF_AUTHORIZE}?{urllib.parse.urlencode(params)}", state)

        # google
        params = dict(common, client_id=cfg["client_id"], redirect_uri=redirect_uri, response_type="code",
                      scope=GOOGLE_SCOPES, access_type="offline", prompt="consent", include_granted_scopes="true")
        return StartResult(f"{GOOGLE_AUTHORIZE}?{urllib.parse.urlencode(params)}", state)

    def _gc_states(self) -> None:
        self.db.execute("DELETE FROM oauth_states WHERE created_at<?", (time.time() - STATE_TTL,))

    # -------------------------------------------------------------- complete
    async def complete(self, state: str, code: str, client: httpx.AsyncClient) -> int:
        row = self.db.one("SELECT * FROM oauth_states WHERE state=?", (state,))
        if not row or row["created_at"] < time.time() - STATE_TTL:
            raise OAuthError("This sign-in link expired or was already used. Start again.")
        self.db.execute("DELETE FROM oauth_states WHERE state=?", (state,))  # single use
        provider = row["provider"]
        payload = json.loads(row["payload"] or "{}")
        verifier = row["verifier"]
        redirect_uri = row["redirect_uri"]
        code = code.strip()

        if provider == "openrouter":
            return await self._complete_openrouter(code, verifier, payload, client)
        if provider == "huggingface":
            return await self._complete_hf(code, verifier, redirect_uri, payload, client)
        if provider == "google":
            return await self._complete_google(code, verifier, redirect_uri, payload, client)
        raise OAuthError(f"Unknown provider in state: {provider}")

    def _create(self, provider: str, auth_type: str, secret: dict, meta: dict, payload: dict) -> int:
        label = payload.get("label") or meta.get("identity") or provider
        return self.db.create_account(
            provider=provider,
            label=label,
            auth_type=auth_type,
            secret=self.box.seal(secret),
            tags=payload.get("tags") or [],
            meta={**meta, **({"project_id": payload["project_id"]} if payload.get("project_id") else {})},
            priority=int(payload.get("priority") or 10),
            monthly_budget=payload.get("monthly_budget"),
        )

    async def _complete_openrouter(self, code: str, verifier: str, payload: dict, client: httpx.AsyncClient) -> int:
        r = await client.post(
            OPENROUTER_EXCHANGE,
            json={"code": code, "code_verifier": verifier, "code_challenge_method": "S256"},
        )
        if r.status_code != 200:
            raise OAuthError(f"OpenRouter refused the sign-in code ({r.status_code}): {r.text[:300]}")
        key = r.json().get("key")
        if not key:
            raise OAuthError("OpenRouter did not return a key.")
        meta: dict[str, Any] = {}
        try:
            info = await client.get(OPENROUTER_KEYINFO, headers={"Authorization": f"Bearer {key}"})
            if info.status_code == 200:
                data = info.json().get("data", {})
                meta = {"identity": data.get("label"), "key_limit": data.get("limit")}
        except httpx.HTTPError:
            pass
        return self._create("openrouter", "oauth_openrouter", {"api_key": key}, meta, payload)

    async def _token_request(self, url: str, form: dict, client: httpx.AsyncClient, cfg: dict) -> dict:
        form = {k: v for k, v in form.items() if v}
        if cfg.get("client_secret"):
            form["client_secret"] = cfg["client_secret"]
        r = await client.post(url, data=form, headers={"Accept": "application/json"})
        if r.status_code != 200:
            raise OAuthError(f"Token endpoint said {r.status_code}: {r.text[:300]}")
        return r.json()

    async def _complete_hf(self, code, verifier, redirect_uri, payload, client) -> int:
        cfg = self.client_config("huggingface")
        tok = await self._token_request(HF_TOKEN, {
            "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
            "client_id": cfg["client_id"], "code_verifier": verifier,
        }, client, cfg)
        if "inference-api" not in (tok.get("scope") or HF_SCOPES):
            raise OAuthError("Hugging Face did not grant the inference-api scope. Tick it on the consent screen.")
        identity = None
        try:
            ui = await client.get(HF_USERINFO, headers={"Authorization": f"Bearer {tok['access_token']}"})
            if ui.status_code == 200:
                identity = ui.json().get("preferred_username") or ui.json().get("name")
        except httpx.HTTPError:
            pass
        return self._create("huggingface", "oauth_hf", _token_secret(tok), {"identity": identity}, payload)

    async def _complete_google(self, code, verifier, redirect_uri, payload, client) -> int:
        cfg = self.client_config("google")
        if not payload.get("project_id"):
            raise OAuthError("A Google Cloud project ID is required for Gemini sign-in.")
        tok = await self._token_request(GOOGLE_TOKEN, {
            "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
            "client_id": cfg["client_id"], "code_verifier": verifier,
        }, client, cfg)
        identity = None
        try:
            ui = await client.get(GOOGLE_USERINFO, headers={"Authorization": f"Bearer {tok['access_token']}"})
            if ui.status_code == 200:
                identity = ui.json().get("email")
        except httpx.HTTPError:
            pass
        return self._create("google", "oauth_google", _token_secret(tok), {"identity": identity}, payload)

    # --------------------------------------------------------------- refresh
    async def credentials(self, account: dict, client: httpx.AsyncClient, force_refresh: bool = False) -> dict:
        """Return a dict with `token` (bearer or key) and `kind` ('bearer'|'api_key'|'none')."""
        auth = account["auth_type"]
        if auth == "none":
            return {"kind": "none", "token": ""}
        secret = self.box.open(account.get("secret"))
        if auth in ("api_key", "oauth_openrouter"):
            return {"kind": "api_key", "token": secret.get("api_key", "")}
        # Token-based (HF / Google)
        needs = force_refresh or (secret.get("expires_at") and secret["expires_at"] - 90 < time.time())
        if needs:
            secret = await self._refresh(account, client, force=force_refresh)
        return {"kind": "bearer", "token": secret.get("access_token", "")}

    async def _refresh(self, account: dict, client: httpx.AsyncClient, force: bool = False) -> dict:
        lock = self._refresh_locks.setdefault(account["id"], asyncio.Lock())
        async with lock:
            fresh = self.db.get_account(account["id"]) or account
            secret = self.box.open(fresh.get("secret"))
            if not force and secret.get("expires_at", 0) - 90 > time.time():
                return secret  # someone else refreshed while we waited
            rt = secret.get("refresh_token")
            if not rt:
                raise OAuthError("Sign-in expired and there is no refresh token. Sign in again for this account.")
            provider = account["provider"]
            cfg = self.client_config(provider)
            url = HF_TOKEN if provider == "huggingface" else GOOGLE_TOKEN
            tok = await self._token_request(url, {
                "grant_type": "refresh_token", "refresh_token": rt, "client_id": cfg.get("client_id"),
            }, client, cfg)
            new_secret = _token_secret(tok, previous_refresh=rt)
            self.db.update_account(account["id"], secret=self.box.seal(new_secret), last_error=None)
            account["secret"] = self.box.seal(new_secret)
            return new_secret


def _token_secret(tok: dict, previous_refresh: str | None = None) -> dict:
    expires_in = int(tok.get("expires_in") or 3600)
    return {
        "access_token": tok["access_token"],
        "refresh_token": tok.get("refresh_token") or previous_refresh,
        "expires_at": time.time() + expires_in,
        "scope": tok.get("scope"),
    }
