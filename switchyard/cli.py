"""Command line for Switchyard. Everything the dashboard does, from a terminal.

    switchyard serve
    switchyard connect openrouter --label personal --tags personal
    switchyard signin claude personal
    switchyard run claude personal
    switchyard add-key openai --label business --tags business --budget 50
    switchyard accounts
    switchyard keys create laptop --tags personal
    switchyard route auto "write a python script that renames files"
    switchyard usage --days 7
    switchyard doctor
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import http.server
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser

import httpx

from . import __version__
from .config import load_settings
from .crypto import SecretBox, hash_password, hash_token, mask, new_router_key
from .db import Database
from .engine import AllFailed, Engine
from .oauth import SIGN_IN_PROVIDERS, OAuthError, OAuthManager
from .providers import AUTH_LABELS, PROVIDERS, get_provider
from .router import RouteError, Router, month_start
from .signins import CLIS, SignInError, SignIns

C = {"dim": "\033[2m", "b": "\033[1m", "g": "\033[32m", "r": "\033[31m", "y": "\033[33m", "c": "\033[36m", "x": "\033[0m"}
if not sys.stdout.isatty():
    C = {k: "" for k in C}


def ctx():
    s = load_settings()
    db = Database(s.db_path)
    box = SecretBox(s.data_dir, s.master_key)
    return s, db, box, OAuthManager(db, box, s), Router(db)


def table(rows: list[list], headers: list[str]) -> None:
    rows = [[("" if c is None else str(c)) for c in r] for r in rows]
    widths = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    print(C["b"] + "  ".join(h.ljust(w) for h, w in zip(headers, widths)) + C["x"])
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)))


# ------------------------------------------------------------------ commands
def cmd_serve(a):
    import uvicorn

    from . import updates
    from .app import create_app

    s = load_settings()
    host = a.host or s.host
    port = a.port or s.port
    os.environ["SWITCHYARD_HOST"], os.environ["SWITCHYARD_PORT"] = host, str(port)
    app = create_app()
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level=a.log_level, proxy_headers=True))
    restart = []

    def stop_and_restart():
        restart.append(True)
        server.config.timeout_graceful_shutdown = 5
        server.should_exit = True

    app.state.restart = stop_and_restart  # the dashboard's update button
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if restart:
        updates.restart(["serve", "--host", host, "--port", str(port), "--log-level", a.log_level])
    if not server.started:
        sys.exit(3)  # for example, the port is taken


def cmd_accounts(a):
    _, db, _, _, _ = ctx()
    ms = month_start()
    rows = []
    now = time.time()
    for acc in db.list_accounts():
        spend = db.spend_since(ms, account_id=acc["id"])
        budget = f"${spend:.2f}" + (f"/${acc['monthly_budget']:.0f}" if acc["monthly_budget"] else "")
        status = "off" if not acc["enabled"] else ("cooldown" if acc["cooldown_until"] > now else
                                                     ("error" if acc["last_error"] else "ok"))
        rows.append([acc["id"], acc["label"], get_provider(acc["provider"]).name, AUTH_LABELS[acc["auth_type"]],
                     ",".join(acc["tags"]), acc["priority"], len(db.models_for(acc["id"])), budget, status])
    if not rows:
        print("No accounts yet. Try: switchyard connect openrouter --label personal")
        return
    table(rows, ["id", "label", "provider", "auth", "tags", "prio", "models", "month", "status"])


def cmd_add_key(a):
    s, db, box, oauth, router = ctx()
    prov = get_provider(a.provider)
    key = a.key
    if "api_key" in prov.auth_methods and not key and not (prov.id == "ollama"):
        if prov.key_url:
            print(f"{C['dim']}Get a key at {prov.key_url}{C['x']}")
        key = getpass.getpass(f"{prov.name} API key (hidden): ").strip()
    meta = {}
    if a.base_url:
        meta["base_url"] = a.base_url.rstrip("/")
    if a.project_id:
        meta["project_id"] = a.project_id
    auth = "api_key" if key else "none"
    acc_id = db.create_account(provider=prov.id, label=a.label or prov.id, auth_type=auth,
                               secret=box.seal({"api_key": key}) if key else None, tags=_split(a.tags), meta=meta,
                               priority=a.priority, monthly_budget=a.budget)
    print(f"{C['g']}Added account #{acc_id}{C['x']}")
    _discover(s, db, oauth, router, acc_id)


def _discover(s, db, oauth, router, acc_id):
    async def go():
        async with httpx.AsyncClient(timeout=30) as client:
            eng = Engine(db, router, oauth, client)
            return await eng.refresh_models(db.get_account(acc_id))
    try:
        n = asyncio.run(go())
        print(f"{C['g']}Connection OK, {n} models found (listing models is free).{C['x']}")
    except Exception as exc:  # noqa: BLE001
        print(f"{C['y']}Saved, but the test call failed: {exc}{C['x']}")
        db.update_account(acc_id, last_error=f"model list: {str(exc)[:300]}")


class _Catcher(http.server.BaseHTTPRequestHandler):
    result: dict = {}

    def do_GET(self):  # noqa: N802
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
        _Catcher.result.update(q)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        ok = "code" in q
        self.wfile.write(
            f"<body style='font:18px system-ui;background:#0b0d12;color:#e8ecf3;padding:40px'>"
            f"<h2>{'Got it, you can close this tab' if ok else 'Sign-in failed'}</h2>"
            f"<p>Back to your terminal.</p></body>".encode())

    def log_message(self, *args):
        pass


def cmd_connect(a):
    s, db, box, oauth, router = ctx()
    provider = a.provider
    if provider not in SIGN_IN_PROVIDERS:
        prov = get_provider(provider)
        print(f"{C['y']}{prov.name} has no sign-in option for apps like this.{C['x']} {prov.sign_in_note}")
        print(f"Use: switchyard add-key {provider} --label <name>")
        sys.exit(2)
    if provider == "google" and not a.project_id:
        print("Google sign-in needs --project-id (the Google Cloud project your OAuth client lives in).")
        sys.exit(2)
    payload = {"label": a.label, "tags": _split(a.tags), "priority": a.priority, "monthly_budget": a.budget,
               "project_id": a.project_id}

    if a.headless:
        if provider != "openrouter":
            print("Headless mode only works for OpenRouter.")
            sys.exit(2)
        res = oauth.start(provider, None, payload)
        print(f"\nOpen this on any device, sign in, approve, then copy the code it shows:\n\n  {res.auth_url}\n")
        code = input("Paste the code: ").strip()
        return _finish(s, db, oauth, router, res.state, code)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    host = "127.0.0.1" if provider == "google" else "localhost"
    redirect = f"http://{host}:{port}/oauth/{provider}/callback"
    try:
        res = oauth.start(provider, redirect, payload)
    except OAuthError as e:
        print(f"{C['r']}{e}{C['x']}")
        sys.exit(2)
    srv = http.server.HTTPServer(("127.0.0.1", port), _Catcher)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    print(f"\n{C['b']}Opening your browser to sign in to {get_provider(provider).name}…{C['x']}")
    print(f"{C['dim']}If it doesn't open, visit:{C['x']}\n  {res.auth_url}\n")
    webbrowser.open(res.auth_url)
    deadline = time.time() + 600
    while time.time() < deadline and not _Catcher.result:
        time.sleep(0.3)
    srv.shutdown()
    q = _Catcher.result
    if "code" not in q:
        print(f"{C['r']}No sign-in received ({q.get('error', 'timed out')}).{C['x']}")
        sys.exit(1)
    if q.get("state") and q["state"] != res.state:
        print(f"{C['r']}State mismatch, refusing this callback.{C['x']}")
        sys.exit(1)
    _finish(s, db, oauth, router, res.state, q["code"])


def _finish(s, db, oauth, router, state, code):
    async def go():
        async with httpx.AsyncClient(timeout=30) as client:
            return await oauth.complete(state, code, client)
    try:
        acc_id = asyncio.run(go())
    except OAuthError as e:
        print(f"{C['r']}{e}{C['x']}")
        sys.exit(1)
    acc = db.get_account(acc_id)
    print(f"{C['g']}Connected! Account #{acc_id} '{acc['label']}' ({AUTH_LABELS[acc['auth_type']]}).{C['x']}")
    _discover(s, db, oauth, router, acc_id)


def cmd_remove(a):
    _, db, _, _, _ = ctx()
    acc = db.get_account(a.id)
    if not acc:
        print("No such account.")
        sys.exit(1)
    if not a.yes and input(f"Remove '{acc['label']}'? [y/N] ").lower() != "y":
        return
    db.delete_account(a.id)
    print("Removed.")


def cmd_set(a):
    _, db, _, _, _ = ctx()
    acc = db.get_account(a.id)
    if not acc:
        print("No such account.")
        sys.exit(1)
    fields = {}
    if a.priority is not None:
        fields["priority"] = a.priority
    if a.budget is not None:
        fields["monthly_budget"] = a.budget if a.budget > 0 else None
    if a.tags is not None:
        fields["tags"] = _split(a.tags)
    if a.enable:
        fields["enabled"] = 1
    if a.disable:
        fields["enabled"] = 0
    if a.label:
        fields["label"] = db.unique_label(a.label)
    db.update_account(a.id, **fields)
    print("Updated.")


def cmd_keys(a):
    _, db, _, _, _ = ctx()
    if a.action == "create":
        key = new_router_key()
        db.execute("""INSERT INTO router_keys(name,key_hash,key_hint,allowed_tags,allowed_models,monthly_budget,rpm_limit,created_at)
                      VALUES(?,?,?,?,?,?,?,?)""",
                   (a.name or "key", hash_token(key), mask(key), ",".join(_split(a.tags)), a.models or "",
                    a.budget, a.rpm, time.time()))
        print(f"{C['g']}New router key (shown once):{C['x']}\n\n  {key}\n")
    elif a.action == "revoke":
        db.execute("UPDATE router_keys SET revoked=1 WHERE id=?", (a.name,))
        print("Revoked.")
    else:
        ms = month_start()
        rows = [[k["id"], k["name"], k["key_hint"], k["allowed_tags"] or "any", k["allowed_models"] or "any",
                 f"${db.spend_since(ms, router_key_id=k['id']):.2f}", "revoked" if k["revoked"] else "active"]
                for k in db.all("SELECT * FROM router_keys ORDER BY id")]
        table(rows, ["id", "name", "key", "tags", "models", "month", "state"])


def cmd_usage(a):
    _, db, _, _, _ = ctx()
    since = time.time() - a.days * 86400
    t = db.one("SELECT COUNT(*) n, COALESCE(SUM(cost_usd),0) c, COALESCE(SUM(prompt_tokens),0) pi, "
               "COALESCE(SUM(completion_tokens),0) po FROM requests WHERE ts>=?", (since,))
    print(f"{C['b']}Last {a.days} days:{C['x']} {t['n']} requests, ${t['c']:.4f}, "
          f"{t['pi']:,} in / {t['po']:,} out tokens\n")
    rows = db.all("SELECT account_label l, provider p, COUNT(*) n, SUM(cost_usd) c, "
                  "SUM(prompt_tokens+completion_tokens) tk FROM requests WHERE ts>=? AND account_id IS NOT NULL "
                  "GROUP BY account_id ORDER BY c DESC", (since,))
    total = sum(r["c"] or 0 for r in rows) or 1
    table([[r["l"], r["p"], r["n"], f"{r['tk']:,}", f"${r['c']:.4f}",
            "█" * int(20 * (r["c"] or 0) / total)] for r in rows],
          ["account", "provider", "requests", "tokens", "cost", ""])


def cmd_models(a):
    _, db, _, _, router = ctx()
    cat = router.catalog(router.eligible_accounts(None, []))
    for target in sorted(cat):
        if a.filter and a.filter.lower() not in target.lower():
            continue
        print(f"{target}  {C['dim']}{', '.join(acc['label'] for acc, _ in cat[target])}{C['x']}")


def cmd_route(a):
    _, _, _, _, router = ctx()
    try:
        plan = router.plan(a.model, {"messages": [{"role": "user", "content": a.prompt or "hi"}]})
    except RouteError as e:
        print(f"{C['r']}{e.message}{C['x']}")
        sys.exit(1)
    print(f"{C['b']}{plan.reason}{C['x']}")
    for i, att in enumerate(plan.attempts, 1):
        print(f"  {i}. {att.account['label']:<14} {att.account['provider']}/{att.model}  {C['dim']}{att.reason}{C['x']}")
    for s in plan.skipped:
        print(f"  {C['y']}skipped: {s}{C['x']}")


def cmd_chat(a):
    s, db, box, oauth, router = ctx()
    body = {"model": a.model, "messages": [{"role": "user", "content": a.prompt}], "stream": True}
    print(f"{C['dim']}(this is a real request and uses your account credit){C['x']}")

    async def go():
        async with httpx.AsyncClient(timeout=s.request_timeout) as client:
            eng = Engine(db, router, oauth, client)
            res = await eng.run(body, None)
            print(f"{C['c']}→ {res.attempt.account['label']} · {res.attempt.account['provider']}/{res.attempt.model}"
                  f" · {res.plan.reason}{C['x']}\n")
            async for chunk in res.stream:
                for line in chunk.decode(errors="replace").splitlines():
                    if line.startswith("data:") and "[DONE]" not in line:
                        try:
                            obj = json.loads(line[5:])
                        except json.JSONDecodeError:
                            continue
                        for ch in obj.get("choices") or []:
                            sys.stdout.write((ch.get("delta") or {}).get("content") or "")
                            sys.stdout.flush()
            print()
    try:
        asyncio.run(go())
    except (RouteError, AllFailed) as e:
        print(f"{C['r']}{e.message}{C['x']}")
        for err in getattr(e, "errors", []):
            print(f"  {err}")
        sys.exit(1)


def cmd_refresh(a):
    s, db, box, oauth, router = ctx()
    for acc in db.list_accounts(include_disabled=False):
        print(f"{acc['label']}: ", end="", flush=True)
        _discover(s, db, oauth, router, acc["id"])


def cmd_password(a):
    _, db, _, _, _ = ctx()
    pw = getpass.getpass("New dashboard password: ")
    if len(pw) < 8:
        print("Use at least 8 characters.")
        sys.exit(1)
    db.set_setting("admin_password_hash", hash_password(pw))
    print("Password updated.")


def cmd_strategy(a):
    _, db, _, _, _ = ctx()
    db.set_setting("strategy", a.strategy)
    print(f"Routing strategy is now {a.strategy}.")


def cmd_doctor(a):
    s, db, box, oauth, router = ctx()
    print(f"{C['b']}Switchyard {__version__}{C['x']}  data: {s.data_dir.resolve()}")
    print(f"  database      {C['g']}ok{C['x']}  ({s.db_path})")
    ok = True
    for acc in db.list_accounts():
        try:
            box.open(acc.get("secret"))
            dec = f"{C['g']}decrypts{C['x']}"
        except RuntimeError:
            dec, ok = f"{C['r']}CANNOT DECRYPT (master key changed?){C['x']}", False
        print(f"  {acc['label']:<14} {acc['provider']:<12} {dec}  last error: {acc['last_error'] or '-'}")
    ready = oauth.sign_in_ready()
    print(f"\n  sign-in ready: " + ", ".join(f"{k}={'yes' if v else 'needs client id'}" for k, v in ready.items()))
    print(f"  dashboard: {s.base_url}/   api: {s.base_url}/v1")
    sys.exit(0 if ok else 1)


def cmd_signin(a):
    s, db, box, _, _ = ctx()
    signins = SignIns(db, box, s)
    try:
        row = signins.ensure(a.account, a.label)
        cli = CLIS[row["cli"]]
        print(f"{C['b']}Signing in to {cli.name} as '{row['label']}' with {cli.client}…{C['x']}")
        print(f"{C['y']}Adding a second account? Your browser is still signed in to the first one. "
              f"Open the link in a private window.{C['x']}\n")
        ok = signins.login_here(row)
    except SignInError as e:
        print(f"{C['r']}{e}{C['x']}")
        sys.exit(1)
    if not ok:
        print(f"\n{C['r']}Not signed in.{C['x']} Run the same command to try again.")
        sys.exit(1)
    print(f"\n{C['g']}Signed in.{C['x']} Start it from any folder with:\n  {signins.launcher(row)}")


def cmd_signins(a):
    s, db, box, _, _ = ctx()
    signins = SignIns(db, box, s)
    rows = []
    for row in signins.list():
        st = signins.status(row)
        rows.append([row["cli"], row["label"], "signed in" if st["signed_in"] else (st["problem"] or "signed out"),
                     st["identity"],
                     ", ".join(f"{w['name']} {w['percent']:.0f}%" for w in signins.usage(row)) or "-",
                     signins.launcher(row)])
    if not rows:
        print("No sign-ins yet. Try: switchyard signin claude personal")
        return
    table(rows, ["account", "label", "status", "who", "used", "start with"])


def cmd_signout(a):
    s, db, box, _, _ = ctx()
    signins = SignIns(db, box, s)
    row = signins.get(a.account, a.label)
    if not row:
        print("No such sign-in.")
        sys.exit(1)
    if not a.yes and input(f"Sign out of {a.account}/{row['label']} and delete its settings and session history? "
                           "[y/N] ").lower() != "y":
        return
    try:
        signins.remove(row)
    except SignInError as e:
        print(f"{C['r']}{e}{C['x']}")
        sys.exit(1)
    print("Signed out.")


def cmd_run(a):
    s, db, box, _, _ = ctx()
    signins = SignIns(db, box, s)
    row = signins.get(a.account, a.label)
    if not row:
        print(f"No {a.account} sign-in called '{a.label}'. Run: switchyard signin {a.account} {a.label}")
        sys.exit(1)
    _launch(s, db, signins, row, a.args[1:] if a.args[:1] == ["--"] else a.args)


def cmd_switch(a):
    """Carry the conversation in this folder over to another account that is already signed in."""
    s, db, box, _, _ = ctx()
    signins = SignIns(db, box, s)
    rows, folder = signins.list(), os.getcwd()
    current = signins.latest_session(folder)
    if a.account:
        row = signins.get(a.account, a.label or "")
        if not row:
            print(f"No such sign-in. You have: {', '.join(r['cli'] + ' ' + r['label'] for r in rows) or 'none'}")
            sys.exit(1)
    else:
        if not rows:
            print("No sign-ins yet. Try: switchyard signin claude personal")
            sys.exit(1)
        for n, r in enumerate(rows, 1):
            used = ", ".join(f"{w['name']} {w['percent']:.0f}% used" for w in signins.usage(r))
            here = "  (last used in this folder)" if current and current.account["id"] == r["id"] else ""
            print(f"  {C['b']}{n}{C['x']}  {CLIS[r['cli']].name:<8} {r['label']:<14} {C['dim']}{used}{here}{C['x']}")
        try:
            choice = input("Continue on which account? ").strip()
        except (EOFError, KeyboardInterrupt):
            choice = ""
        if not choice.isdecimal() or not 1 <= int(choice) <= len(rows):
            print("Nothing changed.")
            sys.exit(1)
        row = rows[int(choice) - 1]
    if current and current.account["id"] == row["id"]:
        go_on = "--continue" if row["cli"] == "claude" else "resume --last"
        print(f"The latest session in this folder is already on {row['cli']} {row['label']}. "
              f"Reopen it with: switchyard run {row['cli']} {row['label']} {go_on}")
        sys.exit(1)
    args = []
    if current:
        args = signins.hand_over(current, row, folder)
        old = current.account
        print(f"{C['g']}Handing the conversation from {old['cli']} {old['label']} to {row['cli']} {row['label']}."
              f"{C['x']}")
    else:
        print("No earlier session found in this folder, so this starts a new one.")
    _launch(s, db, signins, row, args)


def _launch(s, db, signins, row, args):
    base = db.get_setting("local_url") or s.local_url
    try:
        httpx.get(f"{base}/health", timeout=5, trust_env=False).raise_for_status()
    except httpx.HTTPError:
        print(f"{C['r']}Switchyard is not running at {base}.{C['x']} Start it first (switchyard serve), then try again.")
        sys.exit(1)
    try:
        cmd, env = signins.command(row, base, args)
    except SignInError as e:
        print(f"{C['r']}{e}{C['x']}")
        sys.exit(1)
    for warning in signins.warnings():
        print(f"{C['y']}{warning}{C['x']}")
    db.close()
    signal.signal(signal.SIGINT, lambda *_: None)  # Ctrl+C belongs to the CLI, not to this wrapper
    sys.exit(subprocess.run(cmd, env=env).returncode)


def cmd_desktop(a):
    from . import desktop

    s, db, box, oauth, router = ctx()
    signins = SignIns(db, box, s)
    if a.action == "serve":
        return desktop.Server(s, db, oauth, router, signins).serve()
    try:
        files = desktop.install(signins) if a.action == "install" else desktop.uninstall()
    except (ValueError, OSError) as e:
        print(f"{C['r']}{e}{C['x']}")
        sys.exit(1)
    for f in files:
        print(f"Updated {f}")
    print("Quit Claude Desktop completely and open it again." if files else "Nothing to remove.")


def cmd_test_subscriptions(a):
    from . import subtest

    s, db, box, _, _ = ctx()
    signins = SignIns(db, box, s)
    sys.exit(subtest.run(profiles=[(CLIS[r["cli"]], r["label"], signins.home(r)) for r in signins.list()]))


def cmd_providers(a):
    how = {"api_key": "API key", "none": "nothing (local)"}
    rows = [[p.id, p.name, ", ".join(how.get(m, "sign in") for m in p.auth_methods), p.sign_in_note[:70]]
            for p in PROVIDERS.values()]
    table(rows, ["id", "name", "how to connect", "notes"])


def _split(v):
    return [t.strip().lower() for t in (v or "").split(",") if t.strip()]


def main(argv=None):
    p = argparse.ArgumentParser(prog="switchyard", description="Your own OpenRouter for your own accounts.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("serve", help="run the router + dashboard")
    sp.add_argument("--host")
    sp.add_argument("--port", type=int)
    sp.add_argument("--log-level", default="info")
    sp.set_defaults(fn=cmd_serve)

    sub.add_parser("test-subscriptions", help="try every Claude / ChatGPT sign-in through the router"
                   ).set_defaults(fn=cmd_test_subscriptions)
    for name, fn, text in (("signin", cmd_signin, "sign in to a Claude or ChatGPT account (as many as you own)"),
                           ("signout", cmd_signout, "sign out and delete that profile"),
                           ("run", cmd_run, "start Claude Code or Codex on one of your sign-ins")):
        sp = sub.add_parser(name, help=text)
        sp.add_argument("account", choices=sorted(CLIS))
        sp.add_argument("label", help="your name for it, e.g. personal or work")
        if name == "signout":
            sp.add_argument("-y", "--yes", action="store_true")
        if name == "run":
            sp.add_argument("args", nargs=argparse.REMAINDER, help="passed on to the CLI")
        sp.set_defaults(fn=fn)
    sp = sub.add_parser("desktop", help="add Switchyard's tools to the Claude Desktop app")
    sp.add_argument("action", choices=["install", "uninstall", "serve"], help="serve is what Claude Desktop runs")
    sp.set_defaults(fn=cmd_desktop)
    sp = sub.add_parser("switch", help="carry the conversation in this folder over to another account")
    sp.add_argument("account", nargs="?", choices=sorted(CLIS))
    sp.add_argument("label", nargs="?")
    sp.set_defaults(fn=cmd_switch)
    sub.add_parser("signins", help="list Claude / ChatGPT sign-ins").set_defaults(fn=cmd_signins)
    sub.add_parser("accounts", help="list accounts").set_defaults(fn=cmd_accounts)
    sub.add_parser("providers", help="list providers and how each connects").set_defaults(fn=cmd_providers)

    sp = sub.add_parser("connect", help="sign in to a provider (openrouter, huggingface, google)")
    sp.add_argument("provider", choices=sorted(PROVIDERS))
    sp.add_argument("--label")
    sp.add_argument("--tags", help="comma list, e.g. personal or business")
    sp.add_argument("--priority", type=int, default=10)
    sp.add_argument("--budget", type=float, help="monthly budget in USD")
    sp.add_argument("--project-id", help="Google Cloud project (google only)")
    sp.add_argument("--headless", action="store_true", help="no browser here: copy/paste a code (OpenRouter)")
    sp.set_defaults(fn=cmd_connect)

    sp = sub.add_parser("add-key", help="add an account with an API key")
    sp.add_argument("provider", choices=sorted(PROVIDERS))
    sp.add_argument("--label")
    sp.add_argument("--tags")
    sp.add_argument("--priority", type=int, default=10)
    sp.add_argument("--budget", type=float)
    sp.add_argument("--base-url")
    sp.add_argument("--project-id")
    sp.add_argument("--key", help="the key (omit to be prompted without echo)")
    sp.set_defaults(fn=cmd_add_key)

    sp = sub.add_parser("set", help="change an account")
    sp.add_argument("id", type=int)
    sp.add_argument("--label")
    sp.add_argument("--tags")
    sp.add_argument("--priority", type=int)
    sp.add_argument("--budget", type=float, help="0 removes the budget")
    sp.add_argument("--enable", action="store_true")
    sp.add_argument("--disable", action="store_true")
    sp.set_defaults(fn=cmd_set)

    sp = sub.add_parser("remove", help="remove an account")
    sp.add_argument("id", type=int)
    sp.add_argument("-y", "--yes", action="store_true")
    sp.set_defaults(fn=cmd_remove)

    sp = sub.add_parser("keys", help="router keys your apps use")
    sp.add_argument("action", choices=["list", "create", "revoke"], nargs="?", default="list")
    sp.add_argument("name", nargs="?", help="name (create) or id (revoke)")
    sp.add_argument("--tags", help="only use accounts with these tags")
    sp.add_argument("--models", help="comma list of allowed provider/model globs")
    sp.add_argument("--budget", type=float)
    sp.add_argument("--rpm", type=int)
    sp.set_defaults(fn=cmd_keys)

    sp = sub.add_parser("usage", help="spend and tokens per account")
    sp.add_argument("--days", type=int, default=30)
    sp.set_defaults(fn=cmd_usage)

    sp = sub.add_parser("models", help="every model you can reach")
    sp.add_argument("filter", nargs="?")
    sp.set_defaults(fn=cmd_models)

    sp = sub.add_parser("route", help="explain where a request would go (free, sends nothing)")
    sp.add_argument("model")
    sp.add_argument("prompt", nargs="?")
    sp.set_defaults(fn=cmd_route)

    sp = sub.add_parser("chat", help="send one real message through the router")
    sp.add_argument("model")
    sp.add_argument("prompt")
    sp.set_defaults(fn=cmd_chat)

    sp = sub.add_parser("strategy", help="set the account picking strategy")
    sp.add_argument("strategy", choices=["priority", "round_robin", "least_spend", "fastest", "weighted"])
    sp.set_defaults(fn=cmd_strategy)

    sub.add_parser("refresh-models", help="re-list models for every account").set_defaults(fn=cmd_refresh)
    sub.add_parser("set-password", help="change the dashboard password").set_defaults(fn=cmd_password)
    sub.add_parser("doctor", help="check everything").set_defaults(fn=cmd_doctor)

    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
