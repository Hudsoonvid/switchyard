"""FastAPI app: the OpenAI-compatible /v1 API, the admin API, sign-in callbacks and the dashboard."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, autoroute, passthrough, updates
from .config import Settings, load_settings
from .crypto import SecretBox, hash_password, hash_token, mask, new_router_key, verify_password
from .db import Database
from .engine import AllFailed, Engine
from .oauth import SIGN_IN_PROVIDERS, OAuthError, OAuthManager
from .providers import AUTH_LABELS, PROVIDERS, get_provider
from .router import DEFAULT_ALIASES, STRATEGIES, RouteError, Router, month_start
from .signins import CLIS, SignInError, SignIns

log = logging.getLogger("switchyard")
STATIC = Path(__file__).parent / "static"
SESSION_COOKIE = "switchyard_session"
SESSION_TTL = 7 * 24 * 3600


# --------------------------------------------------------------------------- helpers
def oai_error(status: int, message: str, extra: dict | None = None, headers: dict | None = None) -> JSONResponse:
    kind = {400: "invalid_request_error", 401: "authentication_error", 402: "insufficient_quota",
            403: "permission_error", 404: "not_found_error", 429: "rate_limit_error"}.get(status, "api_error")
    body = {"error": {"message": message, "type": kind, "code": status, **(extra or {})}}
    return JSONResponse(body, status_code=status, headers=headers)


def bootstrap(db: Database, settings: Settings) -> dict[str, str]:
    """First run: admin password + a default router key. Written once to FIRST_RUN.txt."""
    created: dict[str, str] = {}
    if not settings.admin_password and not db.get_setting("admin_password_hash"):
        pw = secrets.token_urlsafe(12)
        db.set_setting("admin_password_hash", hash_password(pw))
        created["admin_password"] = pw
    if not db.one("SELECT 1 FROM router_keys LIMIT 1"):
        key = new_router_key()
        db.execute(
            "INSERT INTO router_keys(name,key_hash,key_hint,created_at) VALUES(?,?,?,?)",
            ("default", hash_token(key), mask(key), time.time()),
        )
        created["router_key"] = key
    if not db.get_setting("session_secret"):
        db.set_setting("session_secret", secrets.token_hex(32))
    if created:
        path = settings.data_dir / "FIRST_RUN.txt"
        lines = ["Switchyard first-run secrets (shown once, delete this file after saving them):", ""]
        if "admin_password" in created:
            lines.append(f"Dashboard password : {created['admin_password']}")
        if "router_key" in created:
            lines.append(f"Default router key : {created['router_key']}")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
    return created


def create_app(settings: Settings | None = None, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    settings = settings or load_settings()
    db = Database(settings.db_path)
    box = SecretBox(settings.data_dir, settings.master_key)
    oauth = OAuthManager(db, box, settings)
    router = Router(db)
    signins = SignIns(db, box, settings)
    first_run = bootstrap(db, settings)
    state: dict[str, Any] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.request_timeout, connect=settings.connect_timeout),
            transport=transport, headers={"User-Agent": f"Switchyard/{__version__}"},
        )
        state["client"] = client
        state["engine"] = Engine(db, router, oauth, client, settings.log_prompts)
        db.set_setting("local_url", settings.local_url)  # `switchyard run` finds the router with this
        signins.refresh_launchers()
        banner(settings, first_run)
        task = asyncio.create_task(_warm_catalog())
        yield
        task.cancel()
        signins.close()
        await client.aclose()
        db.close()

    async def _warm_catalog():
        for acc in db.list_accounts(include_disabled=False):
            if not db.models_for(acc["id"]):
                try:
                    await state["engine"].refresh_models(acc)
                except Exception as exc:  # noqa: BLE001
                    log.info("model discovery for %s failed: %s", acc["label"], exc)

    app = FastAPI(title="Switchyard", version=__version__, lifespan=lifespan, docs_url="/docs", redoc_url=None)
    app.state.db = db
    app.state.settings = settings
    app.state.oauth = oauth
    app.state.router = router
    app.state.signins = signins
    app.state.first_run = first_run
    app.state.internals = state

    def engine() -> Engine:
        return state["engine"]

    # ----------------------------------------------------------------- auth
    def router_key_from(request: Request) -> dict:
        auth = request.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else request.headers.get("x-api-key", "")
        return check_router_key(token)

    def check_router_key(token: str) -> dict:
        if not token:
            raise HTTPException(401, "Missing router key. Send 'Authorization: Bearer sy-...'.")
        row = db.one("SELECT * FROM router_keys WHERE key_hash=? AND revoked=0", (hash_token(token),))
        if not row:
            raise HTTPException(401, "Invalid or revoked router key.")
        if row["rpm_limit"]:
            if db.one("SELECT COUNT(*) n FROM requests WHERE router_key_id=? AND ts>=?",
                      (row["id"], time.time() - 60))["n"] >= row["rpm_limit"]:
                raise HTTPException(429, f"This key is limited to {row['rpm_limit']} requests per minute.")
        if row["monthly_budget"]:
            spent = db.spend_since(month_start(), router_key_id=row["id"])
            if spent >= row["monthly_budget"]:
                raise HTTPException(402, f"This key used its monthly budget (${spent:.2f}).")
        return row

    def _session_sig(payload: str) -> str:
        secret = db.get_setting("session_secret", "")
        return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()

    def make_session() -> str:
        payload = f"{int(time.time()) + SESSION_TTL}.{secrets.token_hex(8)}"
        return f"{payload}.{_session_sig(payload)}"

    def require_admin(request: Request) -> None:
        cookie = request.cookies.get(SESSION_COOKIE, "")
        try:
            exp, nonce, sig = cookie.split(".")
        except ValueError:
            raise HTTPException(401, "Log in first.") from None
        payload = f"{exp}.{nonce}"
        if not hmac.compare_digest(sig, _session_sig(payload)) or int(exp) < time.time():
            raise HTTPException(401, "Session expired. Log in again.")

    def check_password(pw: str) -> bool:
        if settings.admin_password:
            return hmac.compare_digest(pw, settings.admin_password)
        stored = db.get_setting("admin_password_hash")
        return bool(stored) and verify_password(pw, stored)

    @app.exception_handler(HTTPException)
    async def http_exc(request: Request, exc: HTTPException):
        if request.url.path.startswith(("/v1", "/anthropic", "/codex")):
            return oai_error(exc.status_code, str(exc.detail))
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    # ------------------------------------------------------------ /v1 (OpenAI)
    async def _serve(body: dict, key_row: dict | None, endpoint: str = "chat"):
        try:
            result = await engine().run(body, key_row, endpoint=endpoint)
        except RouteError as e:
            return oai_error(e.status, e.message)
        except AllFailed as e:
            return oai_error(e.status, e.message, {"attempts": e.errors})
        if result.stream is not None:
            return StreamingResponse(result.stream, media_type="text/event-stream",
                                     headers={**result.headers(), "Cache-Control": "no-cache",
                                              "X-Accel-Buffering": "no"})
        return JSONResponse(result.data, headers=result.headers())

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        key_row = router_key_from(request)
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return oai_error(400, "Body must be JSON.")
        if not isinstance(body, dict) or not body.get("messages"):
            return oai_error(400, "'messages' is required.")
        return await _serve(body, key_row)

    @app.post("/v1/completions")
    async def legacy_completions(request: Request):
        """Old-style completions, served by turning the prompt into a chat message."""
        key_row = router_key_from(request)
        body = await request.json()
        prompt = body.pop("prompt", "")
        if isinstance(prompt, list):
            prompt = "\n".join(map(str, prompt))
        body["messages"] = [{"role": "user", "content": prompt}]
        if body.get("stream"):
            return await _serve(body, key_row)
        resp = await _serve(body, key_row)
        if isinstance(resp, JSONResponse) and resp.status_code == 200:
            data = json.loads(resp.body)
            data["object"] = "text_completion"
            data["choices"] = [{"index": c["index"], "text": c["message"].get("content") or "",
                                "finish_reason": c.get("finish_reason")} for c in data.get("choices", [])]
            return JSONResponse(data, headers={k: v for k, v in resp.headers.items() if k.startswith("x-switchyard")})
        return resp

    @app.post("/v1/embeddings")
    async def embeddings(request: Request):
        key_row = router_key_from(request)
        body = await request.json()
        if not body.get("model"):
            return oai_error(400, "'model' is required for embeddings (e.g. openai/text-embedding-3-small).")
        return await _serve(body, key_row, endpoint="embeddings")

    @app.get("/v1/models")
    async def list_models(request: Request):
        key_row = router_key_from(request)
        return {"object": "list", "data": _model_list(key_row)}

    def _model_list(key_row: dict | None) -> list[dict]:
        accounts = router.eligible_accounts(key_row, [])
        catalog = router.catalog(accounts)
        now = int(time.time())
        data = [{"id": "auto", "object": "model", "created": now, "owned_by": "switchyard",
                 "description": "Auto router: picks the right model for each request"}]
        cfg = router.settings()
        for tier in cfg["tiers"]:
            data.append({"id": f"auto:{tier}", "object": "model", "created": now, "owned_by": "switchyard"})
        for alias in cfg["aliases"]:
            if autoroute.match_patterns(cfg["aliases"][alias], list(catalog), limit=1, skip_excluded=False):
                data.append({"id": alias, "object": "model", "created": now, "owned_by": "switchyard-alias"})
        for target in sorted(catalog):
            data.append({"id": target, "object": "model", "created": now, "owned_by": target.split("/")[0],
                         "accounts": [a["label"] for a, _ in catalog[target]]})
        return data

    # ------------------------------------- bring your own subscription
    passthrough.mount(app, db, lambda: state["client"], check_router_key, signins.record_usage)

    # --------------------------------------------------------------- health
    @app.get("/health")
    async def health():
        accs = db.list_accounts(include_disabled=False)
        now = time.time()
        return {"ok": True, "version": __version__, "accounts": len(accs),
                "cooling_down": [a["label"] for a in accs if a["cooldown_until"] > now]}

    # ------------------------------------------------------------ admin API
    @app.post("/api/login")
    async def login(request: Request):
        body = await request.json()
        if not check_password(str(body.get("password", ""))):
            await asyncio.sleep(0.6)
            raise HTTPException(401, "Wrong password.")
        resp = JSONResponse({"ok": True})
        resp.set_cookie(SESSION_COOKIE, make_session(), max_age=SESSION_TTL, httponly=True, samesite="lax",
                        secure=settings.base_url.startswith("https"))
        return resp

    @app.post("/api/logout")
    async def logout():
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(SESSION_COOKIE)
        return resp

    @app.get("/api/me")
    async def me(request: Request):
        require_admin(request)
        return {"ok": True, "version": __version__, "base_url": settings.base_url,
                "first_run": bool((settings.data_dir / "FIRST_RUN.txt").exists())}

    @app.get("/api/update")
    async def update_info(request: Request):
        """Is there a newer release? Asks GitHub at most every few hours."""
        require_admin(request)
        if not updates.enabled():
            return {"version": None}
        seen = state.get("update")
        if not seen or time.time() - seen["at"] > updates.CHECK_EVERY:
            seen = state["update"] = {"at": time.time(), "version": None, "sums": {}}
            try:
                version, sums = updates.parse(
                    await state["client"].get(updates.SUMS_URL, follow_redirects=True, timeout=10))
                if updates.newer(version):
                    seen.update(version=version, sums=sums)
                    if updates.can_install() and updates.file_name() not in sums:
                        seen.update(version=None, at=time.time() - updates.CHECK_EVERY + 600)  # still being built
            except (httpx.HTTPError, updates.UpdateError) as exc:
                log.info("update check failed: %s", exc)
        return {"version": seen["version"], "can_install": updates.can_install(),
                "url": f"{updates.RELEASES}/latest"}

    @app.post("/api/update")
    async def update_now(request: Request):
        require_admin(request)
        found, restart = state.get("update") or {}, getattr(app.state, "restart", None)
        if not found.get("version") or not updates.enabled() or not updates.can_install() or not restart:
            raise HTTPException(400, "There is no update to install here.")
        if state.get("updating"):
            raise HTTPException(409, "Already updating.")
        state["updating"] = True

        def download():
            with updates.http() as client:
                updates.install(client, found["version"], found["sums"])
        try:
            await asyncio.to_thread(download)
        except updates.UpdateError as exc:
            state["updating"] = False
            raise HTTPException(502, f"Could not update: {exc}")
        asyncio.get_running_loop().call_later(0.5, restart)
        return {"ok": True, "version": found["version"]}

    @app.get("/api/providers")
    async def providers(request: Request):
        require_admin(request)
        ready = oauth.sign_in_ready()
        return [{
            "id": p.id, "name": p.name, "kind": p.kind, "base_url": p.base_url, "auth_methods": list(p.auth_methods),
            "key_url": p.key_url, "sign_in": p.id in SIGN_IN_PROVIDERS, "sign_in_ready": ready.get(p.id, False),
            "sign_in_note": p.sign_in_note, "color": p.color, "base_url_editable": p.base_url_editable,
            "redirect_uri": _redirect_hint(settings.base_url, p.id) if p.id in SIGN_IN_PROVIDERS else None,
        } for p in PROVIDERS.values()]

    def _account_view(a: dict) -> dict:
        ms = month_start()
        secret_hint = ""
        try:
            s = oauth.box.open(a.get("secret"))
            secret_hint = mask(s.get("api_key") or s.get("access_token") or "")
            expires = s.get("expires_at")
        except RuntimeError:
            expires = None
            secret_hint = "(cannot decrypt)"
        stats = db.one("SELECT COUNT(*) n, COALESCE(SUM(cost_usd),0) c, COALESCE(SUM(prompt_tokens+completion_tokens),0) t "
                       "FROM requests WHERE account_id=? AND ts>=?", (a["id"], ms))
        return {
            "id": a["id"], "provider": a["provider"], "provider_name": get_provider(a["provider"]).name,
            "label": a["label"], "tags": a["tags"], "auth_type": a["auth_type"],
            "auth_label": AUTH_LABELS.get(a["auth_type"], a["auth_type"]), "secret_hint": secret_hint,
            "token_expires_at": expires, "meta": {k: v for k, v in a["meta"].items() if k != "headers"},
            "priority": a["priority"], "weight": a["weight"], "monthly_budget": a["monthly_budget"],
            "enabled": bool(a["enabled"]), "cooldown_until": a["cooldown_until"], "last_error": a["last_error"],
            "latency_ms": round(a["latency_ewma"]) if a["latency_ewma"] else None,
            "models": len(db.models_for(a["id"])), "month_requests": stats["n"], "month_spend": stats["c"],
            "month_tokens": stats["t"], "color": get_provider(a["provider"]).color,
        }

    @app.get("/api/accounts")
    async def accounts(request: Request):
        require_admin(request)
        return [_account_view(a) for a in db.list_accounts()]

    @app.post("/api/accounts")
    async def add_account(request: Request):
        """Add an API-key (or no-auth/local) account."""
        require_admin(request)
        b = await request.json()
        prov = get_provider(b.get("provider", ""))
        auth_type = "none" if "none" in prov.auth_methods and not b.get("api_key") else "api_key"
        if auth_type == "api_key" and not b.get("api_key"):
            raise HTTPException(400, "Paste the API key.")
        meta = {}
        if b.get("base_url"):
            if not prov.base_url_editable:
                raise HTTPException(400, f"{prov.name} has a fixed base URL.")
            meta["base_url"] = b["base_url"].rstrip("/")
        elif prov.id == "custom":
            raise HTTPException(400, "Custom providers need a base URL.")
        if b.get("project_id"):
            meta["project_id"] = b["project_id"]
        acc_id = db.create_account(
            provider=prov.id, label=b.get("label") or prov.id, auth_type=auth_type,
            secret=oauth.box.seal({"api_key": b["api_key"].strip()}) if auth_type == "api_key" else None,
            tags=_tags(b.get("tags")), meta=meta, priority=int(b.get("priority") or 10),
            weight=int(b.get("weight") or 1), monthly_budget=_float(b.get("monthly_budget")),
        )
        asyncio.create_task(_discover(acc_id))
        return {"id": acc_id}

    async def _discover(acc_id: int):
        acc = db.get_account(acc_id)
        if not acc:
            return
        try:
            n = await engine().refresh_models(acc)
            db.update_account(acc_id, last_error=None)
            log.info("discovered %d models for %s", n, acc["label"])
        except Exception as exc:  # noqa: BLE001
            db.update_account(acc_id, last_error=f"model list: {str(exc)[:300]}")

    @app.patch("/api/accounts/{acc_id}")
    async def edit_account(acc_id: int, request: Request):
        require_admin(request)
        acc = db.get_account(acc_id) or _404()
        b = await request.json()
        fields: dict[str, Any] = {}
        for k in ("label", "priority", "weight", "enabled"):
            if k in b:
                fields[k] = int(b[k]) if k in ("priority", "weight", "enabled") else str(b[k]).strip()
        if "label" in fields and fields["label"] != acc["label"]:
            fields["label"] = db.unique_label(fields["label"])
        if "tags" in b:
            fields["tags"] = _tags(b["tags"])
        if "monthly_budget" in b:
            fields["monthly_budget"] = _float(b["monthly_budget"])
        if "api_key" in b and b["api_key"]:
            fields["secret"] = oauth.box.seal({"api_key": b["api_key"].strip()})
        meta = dict(acc["meta"])
        for k in ("base_url", "project_id"):
            if k in b:
                if b[k]:
                    meta[k] = str(b[k]).rstrip("/")
                else:
                    meta.pop(k, None)
        fields["meta"] = meta
        if b.get("clear_cooldown"):
            fields["cooldown_until"] = 0
            fields["last_error"] = None
        db.update_account(acc_id, **fields)
        return _account_view(db.get_account(acc_id))

    @app.delete("/api/accounts/{acc_id}")
    async def remove_account(acc_id: int, request: Request):
        require_admin(request)
        db.get_account(acc_id) or _404()
        db.delete_account(acc_id)
        return {"ok": True}

    @app.post("/api/accounts/{acc_id}/models")
    async def refresh_account_models(acc_id: int, request: Request):
        """Also the free 'test connection' button: listing models costs nothing."""
        require_admin(request)
        acc = db.get_account(acc_id) or _404()
        t0 = time.time()
        try:
            n = await engine().refresh_models(acc)
        except Exception as exc:  # noqa: BLE001
            db.update_account(acc_id, last_error=f"test failed: {str(exc)[:300]}")
            return {"ok": False, "error": str(exc)[:500]}
        db.update_account(acc_id, last_error=None, cooldown_until=0)
        return {"ok": True, "models": n, "ms": int((time.time() - t0) * 1000)}

    @app.get("/api/accounts/{acc_id}/models")
    async def account_models(acc_id: int, request: Request):
        require_admin(request)
        db.get_account(acc_id) or _404()
        return db.models_for(acc_id)

    # ---------------------------------------------------------- sign in
    @app.post("/api/oauth/{provider}/start")
    async def oauth_start(provider: str, request: Request):
        require_admin(request)
        b = await request.json()
        payload = {"label": b.get("label"), "tags": _tags(b.get("tags")), "priority": b.get("priority"),
                   "monthly_budget": _float(b.get("monthly_budget")), "project_id": b.get("project_id")}
        redirect = None if b.get("headless") else f"{settings.base_url}/oauth/{provider}/callback"
        try:
            res = oauth.start(provider, redirect, payload)
        except OAuthError as e:
            raise HTTPException(400, str(e)) from e
        return {"auth_url": res.auth_url, "state": res.state, "headless": res.headless}

    @app.post("/api/oauth/complete")
    async def oauth_complete(request: Request):
        """Headless finish: paste the code that OpenRouter showed you."""
        require_admin(request)
        b = await request.json()
        try:
            acc_id = await oauth.complete(b.get("state", ""), b.get("code", ""), state["client"])
        except OAuthError as e:
            raise HTTPException(400, str(e)) from e
        asyncio.create_task(_discover(acc_id))
        return {"id": acc_id}

    @app.get("/oauth/{provider}/callback")
    async def oauth_callback(provider: str, request: Request):
        q = request.query_params
        if q.get("error"):
            return _callback_page(False, f"{provider} said: {q.get('error_description') or q.get('error')}")
        code, st = q.get("code"), q.get("state")
        if not code or not st:
            return _callback_page(False, "Missing code or state in the callback.")
        row = db.one("SELECT provider FROM oauth_states WHERE state=?", (st,))
        if not row or row["provider"] != provider:
            return _callback_page(False, "Unknown or expired sign-in. Start again from the dashboard.")
        try:
            acc_id = await oauth.complete(st, code, state["client"])
        except OAuthError as e:
            return _callback_page(False, str(e))
        asyncio.create_task(_discover(acc_id))
        return RedirectResponse(f"/#accounts?connected={acc_id}", status_code=303)

    @app.post("/api/oauth-clients/{provider}")
    async def save_oauth_client(provider: str, request: Request):
        require_admin(request)
        if provider not in ("huggingface", "google"):
            raise HTTPException(400, "Only Hugging Face and Google need your own OAuth client.")
        b = await request.json()
        if not b.get("client_id"):
            raise HTTPException(400, "client_id is required.")
        oauth.set_client_config(provider, b["client_id"], b.get("client_secret", ""))
        return {"ok": True}

    # ------------------------------------ Claude / ChatGPT sign-in profiles
    def _signin(signin_id: int) -> dict:
        return signins.by_id(signin_id) or _404()

    async def _signin_view(row: dict) -> dict:
        cli = CLIS[row["cli"]]
        stats = db.one("SELECT COUNT(*) n, COALESCE(SUM(prompt_tokens+completion_tokens),0) t, MAX(ts) last "
                       "FROM requests WHERE router_key_id=? AND ts>=?", (row["router_key_id"], month_start()))
        return {"id": row["id"], "cli": row["cli"], "label": row["label"], "name": cli.name, "client": cli.client,
                "color": cli.color, "launcher": str(signins.launcher(row)), "month_requests": stats["n"],
                "month_tokens": stats["t"], "last_used_at": stats["last"],
                "usage": signins.usage(row), "near_limit": bool(signins.near_limit(row)),
                **await asyncio.to_thread(signins.status, row)}

    @app.get("/api/signins")
    async def list_signins(request: Request):
        require_admin(request)
        rows = await asyncio.gather(*(_signin_view(r) for r in signins.list()))
        return {"clis": [{"id": c.id, "name": c.name, "client": c.client, "color": c.color, "install": c.install,
                          "installed": bool(shutil.which(c.binary))} for c in CLIS.values()], "signins": rows,
                "switcher": str(signins.switcher())}

    @app.get("/api/plan-warnings")
    async def plan_warnings(request: Request):
        require_admin(request)
        return signins.warnings()

    @app.post("/api/signins")
    async def start_signin(request: Request):
        """Create (or reuse) a profile and start the official CLI's own sign-in in it."""
        require_admin(request)
        b = await request.json()
        try:
            row = signins.ensure(str(b.get("cli", "")), str(b.get("label", "")))
            await asyncio.to_thread(signins.start_login, row)
        except (SignInError, OSError) as e:
            raise HTTPException(400, str(e)) from e
        return {"id": row["id"]}

    @app.get("/api/signins/{signin_id}/login")
    async def signin_progress(signin_id: int, request: Request):
        require_admin(request)
        return signins.login_view(_signin(signin_id))

    @app.post("/api/signins/{signin_id}/code")
    async def signin_code(signin_id: int, request: Request):
        require_admin(request)
        try:
            signins.submit_code(_signin(signin_id), str((await request.json()).get("code", "")))
        except SignInError as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True}

    @app.delete("/api/signins/{signin_id}/login")
    async def cancel_signin(signin_id: int, request: Request):
        require_admin(request)
        await asyncio.to_thread(signins.cancel_login, _signin(signin_id))
        return {"ok": True}

    @app.delete("/api/signins/{signin_id}")
    async def remove_signin(signin_id: int, request: Request):
        require_admin(request)
        try:
            await asyncio.to_thread(signins.remove, _signin(signin_id))
        except SignInError as e:
            raise HTTPException(409, str(e)) from e
        return {"ok": True}

    # ------------------------------------------------------------ router keys
    @app.get("/api/keys")
    async def keys(request: Request):
        require_admin(request)
        ms = month_start()
        rows = db.all("SELECT * FROM router_keys ORDER BY revoked, id")
        for r in rows:
            r.pop("key_hash", None)
            r["month_spend"] = db.spend_since(ms, router_key_id=r["id"])
        return rows

    @app.post("/api/keys")
    async def create_key(request: Request):
        require_admin(request)
        b = await request.json()
        key = new_router_key()
        db.execute(
            """INSERT INTO router_keys(name,key_hash,key_hint,allowed_tags,allowed_models,monthly_budget,rpm_limit,created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (b.get("name") or "key", hash_token(key), mask(key), ",".join(_tags(b.get("allowed_tags"))),
             ",".join(x.strip() for x in str(b.get("allowed_models") or "").split(",") if x.strip()),
             _float(b.get("monthly_budget")), int(b["rpm_limit"]) if b.get("rpm_limit") else None, time.time()),
        )
        return {"key": key}

    @app.delete("/api/keys/{key_id}")
    async def revoke_key(key_id: int, request: Request):
        require_admin(request)
        db.execute("UPDATE router_keys SET revoked=1 WHERE id=?", (key_id,))
        return {"ok": True}

    # -------------------------------------------------------- usage & logs
    @app.get("/api/usage")
    async def usage(request: Request, days: int = 30):
        require_admin(request)
        since = time.time() - days * 86400
        totals = db.one("""SELECT COUNT(*) requests, COALESCE(SUM(cost_usd),0) cost,
                           COALESCE(SUM(prompt_tokens),0) prompt_tokens, COALESCE(SUM(completion_tokens),0) completion_tokens,
                           COALESCE(AVG(CASE WHEN status=200 THEN latency_ms END),0) avg_latency,
                           COALESCE(SUM(CASE WHEN status<>200 THEN 1 ELSE 0 END),0) errors,
                           COALESCE(SUM(CASE WHEN attempts>1 AND status=200 THEN 1 ELSE 0 END),0) saved_by_fallback
                           FROM requests WHERE ts>=?""", (since,))
        by_account = db.all("""SELECT account_label label, provider, COUNT(*) requests, SUM(cost_usd) cost,
                               SUM(prompt_tokens+completion_tokens) tokens FROM requests
                               WHERE ts>=? AND account_id IS NOT NULL GROUP BY account_id ORDER BY cost DESC""", (since,))
        by_model = db.all("""SELECT provider||'/'||model model, COUNT(*) requests, SUM(cost_usd) cost,
                             SUM(prompt_tokens+completion_tokens) tokens FROM requests
                             WHERE ts>=? AND model IS NOT NULL GROUP BY provider, model ORDER BY requests DESC LIMIT 15""",
                          (since,))
        by_key = db.all("""SELECT COALESCE(k.name,'dashboard') name, COUNT(*) requests, SUM(r.cost_usd) cost
                           FROM requests r LEFT JOIN router_keys k ON k.id=r.router_key_id WHERE r.ts>=?
                           GROUP BY r.router_key_id ORDER BY cost DESC""", (since,))
        daily = db.all("""SELECT date(ts,'unixepoch') day, account_label label, SUM(cost_usd) cost, COUNT(*) requests
                          FROM requests WHERE ts>=? GROUP BY day, account_label ORDER BY day""", (since,))
        tiers = db.all("""SELECT route_reason reason, COUNT(*) n FROM requests WHERE ts>=? AND route_reason LIKE 'auto%'
                          GROUP BY route_reason ORDER BY n DESC LIMIT 10""", (since,))
        return {"days": days, "totals": totals, "by_account": by_account, "by_model": by_model,
                "by_key": by_key, "daily": daily, "auto": tiers}

    @app.get("/api/requests")
    async def recent_requests(request: Request, limit: int = 100):
        require_admin(request)
        return db.all("SELECT * FROM requests ORDER BY id DESC LIMIT ?", (min(limit, 1000),))

    # ------------------------------------------------------------ settings
    @app.get("/api/settings")
    async def get_settings(request: Request):
        require_admin(request)
        cfg = router.settings()
        return {**cfg, "strategies": list(STRATEGIES), "default_aliases": DEFAULT_ALIASES,
                "default_tiers": autoroute.DEFAULT_TIERS,
                "custom_aliases": db.get_setting("aliases", {}) or {},
                "custom_tiers": db.get_setting("tiers", {}) or {},
                "price_overrides": db.get_setting("price_overrides", []) or [],
                "oauth_clients": {p: {"client_id": c.get("client_id", ""), "has_secret": bool(c.get("client_secret"))}
                                  for p, c in (("huggingface", oauth.client_config("huggingface")),
                                               ("google", oauth.client_config("google")))}}

    @app.put("/api/settings")
    async def put_settings(request: Request):
        require_admin(request)
        b = await request.json()
        if "strategy" in b:
            if b["strategy"] not in STRATEGIES:
                raise HTTPException(400, f"strategy must be one of {STRATEGIES}")
            db.set_setting("strategy", b["strategy"])
        for k in ("aliases", "fallbacks", "tiers"):
            if k in b:
                if not isinstance(b[k], dict) or not all(isinstance(v, list) for v in b[k].values()):
                    raise HTTPException(400, f"{k} must be an object of name -> list of patterns")
                db.set_setting(k, b[k])
        if "price_overrides" in b:
            db.set_setting("price_overrides", b["price_overrides"])
        if "max_attempts" in b:
            db.set_setting("max_attempts", max(1, min(20, int(b["max_attempts"]))))
        return {"ok": True}

    @app.post("/api/password")
    async def change_password(request: Request):
        require_admin(request)
        b = await request.json()
        if settings.admin_password:
            raise HTTPException(400, "Password is set by SWITCHYARD_ADMIN_PASSWORD. Change it there.")
        if len(b.get("new", "")) < 8:
            raise HTTPException(400, "Use at least 8 characters.")
        db.set_setting("admin_password_hash", hash_password(b["new"]))
        (settings.data_dir / "FIRST_RUN.txt").unlink(missing_ok=True)
        return {"ok": True}

    # ------------------------------------------------ playground + explain
    @app.get("/api/route")
    async def explain_route(request: Request, model: str = "auto", prompt: str = "hi"):
        require_admin(request)
        try:
            plan = router.plan(model, {"messages": [{"role": "user", "content": prompt}]}, None)
        except RouteError as e:
            return {"error": e.message}
        return plan.explain()

    @app.post("/api/playground")
    async def playground(request: Request):
        require_admin(request)
        body = await request.json()
        return await _serve(body, None)

    @app.get("/api/models")
    async def admin_models(request: Request):
        require_admin(request)
        return _model_list(None)

    # ------------------------------------------------------------- static
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    return app


def _redirect_hint(base_url: str, provider: str) -> str:
    """What to register with the provider. HF accepts any port on localhost if you register none."""
    url = f"{base_url}/oauth/{provider}/callback"
    if provider == "huggingface" and base_url.startswith("http://localhost:"):
        url = f"http://localhost/oauth/{provider}/callback"
    return url


def _tags(v: Any) -> list[str]:
    if not v:
        return []
    if isinstance(v, str):
        v = v.split(",")
    return [str(t).strip().lower() for t in v if str(t).strip()]


def _float(v: Any) -> float | None:
    try:
        return float(v) if v not in (None, "", "null") else None
    except (TypeError, ValueError):
        return None


def _404():
    raise HTTPException(404, "Not found.")


def _callback_page(ok: bool, message: str) -> HTMLResponse:
    color = "#3ddc97" if ok else "#ff5c7a"
    html = f"""<!doctype html><meta charset=utf-8><title>Switchyard sign-in</title>
<body style="background:#0b0d12;color:#e8ecf3;font:16px system-ui;display:grid;place-items:center;height:100vh;margin:0">
<div style="max-width:560px;padding:32px;border:1px solid #232a38;border-radius:16px;background:#121621">
<h2 style="color:{color};margin-top:0">{'Connected' if ok else 'Sign-in did not finish'}</h2>
<p>{_esc(message)}</p><p><a style="color:#7aa2ff" href="/#accounts">Back to Switchyard</a></p></div></body>"""
    return HTMLResponse(html, status_code=200 if ok else 400)


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def banner(settings: Settings, first_run: dict[str, str]) -> None:
    lines = [
        "",
        "  ███████╗██╗    ██╗██╗████████╗ ██████╗██╗  ██╗██╗   ██╗ █████╗ ██████╗ ██████╗ ",
        "  ██╔════╝██║    ██║██║╚══██╔══╝██╔════╝██║  ██║╚██╗ ██╔╝██╔══██╗██╔══██╗██╔══██╗",
        "  ███████╗██║ █╗ ██║██║   ██║   ██║     ███████║ ╚████╔╝ ███████║██████╔╝██║  ██║",
        "  ╚════██║██║███╗██║██║   ██║   ██║     ██╔══██║  ╚██╔╝  ██╔══██║██╔══██╗██║  ██║",
        "  ███████║╚███╔███╔╝██║   ██║   ╚██████╗██║  ██║   ██║   ██║  ██║██║  ██║██████╔╝",
        "  ╚══════╝ ╚══╝╚══╝ ╚═╝   ╚═╝    ╚═════╝╚═╝  ╚═╝   ╚═╝   ╚═╝  ╚═╝╚═╝  ╚═╝╚═════╝ ",
        f"  v{__version__}  ·  one endpoint, all your accounts",
        "",
        f"  Dashboard : {settings.base_url}/",
        f"  API base  : {settings.base_url}/v1",
    ]
    if first_run:
        lines.append("")
        lines.append("  FIRST RUN, save these now (also in data/FIRST_RUN.txt):")
        if "admin_password" in first_run:
            lines.append(f"    dashboard password : {first_run['admin_password']}")
        if "router_key" in first_run:
            lines.append(f"    router key         : {first_run['router_key']}")
    print("\n".join(lines) + "\n", flush=True)
