"""Claude Desktop integration: a small local MCP server (stdio, no extra dependencies).

Claude Desktop keeps its own normal sign-in. This only gives it tools: see how much of each
plan is used, and ask any model you reach with your API accounts. `switchyard desktop install`
adds it to Claude Desktop's config file.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Callable

import httpx

from . import __version__
from .config import Settings
from .db import Database
from .engine import AllFailed, Engine
from .oauth import OAuthManager
from .router import RouteError, Router
from .signins import CLIS, SignIns, program

PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
TOOLS = [
    {"name": "plan_usage",
     "description": "Show how much of each of the user's Claude and ChatGPT plans is used, as last seen by "
                    "Switchyard, and the command that starts each one. The user chooses which account to use.",
     "inputSchema": {"type": "object", "properties": {}},
     "annotations": {"readOnlyHint": True}},
    {"name": "list_models",
     "description": "List the models reachable through the user's API accounts in Switchyard.",
     "inputSchema": {"type": "object", "properties": {"filter": {"type": "string"}}},
     "annotations": {"readOnlyHint": True}},
    {"name": "ask_model",
     "description": "Send one prompt to another model through the user's API accounts and return its answer. "
                    "This spends API credit. Use 'auto' to let Switchyard pick the model.",
     "inputSchema": {"type": "object", "required": ["prompt"], "properties": {
         "prompt": {"type": "string"}, "model": {"type": "string", "default": "auto"}}},
     "annotations": {"readOnlyHint": False, "openWorldHint": True}},
]


def usage_text(signins: SignIns) -> str:
    lines = []
    for row in signins.list():
        windows = signins.usage(row)
        used = ", ".join(f"{w['name']} {w['percent']:.0f}% used" for w in windows) or "no usage seen yet"
        near = " (almost out)" if signins.near_limit(row) else ""
        lines.append(f"{CLIS[row['cli']].name} '{row['label']}': {used}{near}. Start with: {signins.launcher(row)}")
    return "\n".join(lines) or "No Claude or ChatGPT sign-ins yet. Add one in the Switchyard dashboard under Accounts."


class Server:
    def __init__(self, s: Settings, db: Database, oauth: OAuthManager, router: Router, signins: SignIns,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.s, self.db, self.oauth, self.router = s, db, oauth, router
        self.signins, self.transport = signins, transport

    async def _ask(self, model: str, prompt: str) -> str:
        async with httpx.AsyncClient(timeout=self.s.request_timeout, transport=self.transport) as client:
            engine = Engine(self.db, self.router, self.oauth, client, self.s.log_prompts)
            res = await engine.run({"model": model, "messages": [{"role": "user", "content": prompt}]}, None)
        text = res.data["choices"][0]["message"].get("content") or ""
        return f"{text}\n\n[{res.attempt.account['provider']}/{res.attempt.model}, account {res.attempt.account['label']}]"

    def call(self, name: str, args: dict) -> str:
        if name == "plan_usage":
            return usage_text(self.signins)
        if name == "list_models":
            wanted = str(args.get("filter") or "").lower()
            models = self.router.catalog(self.router.eligible_accounts(None, []))
            return "\n".join(m for m in sorted(models) if wanted in m.lower()) or "No models found."
        if name == "ask_model":
            if not args.get("prompt"):
                raise ValueError("prompt is required")
            return asyncio.run(self._ask(str(args.get("model") or "auto"), str(args["prompt"])))
        raise ValueError(f"unknown tool: {name}")

    def handle(self, msg: dict) -> dict | None:
        """One JSON-RPC message in, one reply out (None for notifications)."""
        if not isinstance(msg, dict) or "id" not in msg or "method" not in msg:
            return None
        method, params = msg["method"], msg.get("params") or {}
        reply = {"jsonrpc": "2.0", "id": msg["id"]}
        if method == "initialize":
            asked = params.get("protocolVersion")
            return {**reply, "result": {"protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                                        "capabilities": {"tools": {}},
                                        "serverInfo": {"name": "switchyard", "version": __version__}}}
        if method == "ping":
            return {**reply, "result": {}}
        if method == "tools/list":
            return {**reply, "result": {"tools": TOOLS}}
        if method == "tools/call":
            failed = False
            try:
                text = self.call(params.get("name", ""), params.get("arguments") or {})
            except (RouteError, AllFailed) as exc:
                text, failed = exc.message, True
            except Exception as exc:  # noqa: BLE001 - a failing tool must not end the server
                text, failed = f"{type(exc).__name__}: {exc}", True
            return {**reply, "result": {"content": [{"type": "text", "text": text}], "isError": failed}}
        return {**reply, "error": {"code": -32601, "message": f"unknown method: {method}"}}

    def serve(self) -> None:
        out = sys.stdout
        sys.stdout = sys.stderr  # stdout carries the protocol, so stray prints must not reach it
        for stream in (sys.stdin, out):
            stream.reconfigure(encoding="utf-8")
        for line in sys.stdin:
            try:
                answer = self.handle(json.loads(line))
            except ValueError:
                answer = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "invalid JSON"}}
            if answer:
                out.write(json.dumps(answer) + "\n")
                out.flush()


# ------------------------------------------------------------- install
def config_files() -> list[Path]:
    """Claude Desktop's config file. The Windows Store build keeps its own copy, so there can be two."""
    if sys.platform == "darwin":
        return [Path.home() / "Library/Application Support/Claude/claude_desktop_config.json"]
    if os.name == "nt":
        roaming = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming") / "Claude"
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
        store = [p / "LocalCache/Roaming/Claude" for p in local.glob("Packages/Claude_*")]
        found = [d for d in (roaming, *store) if d.is_dir()]
        return [d / "claude_desktop_config.json" for d in found or [roaming]]
    return [Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "Claude/claude_desktop_config.json"]


def edit_configs(change: Callable[[dict], None], files: list[Path] | None = None) -> list[Path]:
    """Change only our entry. Everything else is kept, and the old file is saved next to it."""
    loaded = []
    for path in files or config_files():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig") or "{}") if path.exists() else {}
        except ValueError as exc:
            raise ValueError(f"{path} is not valid JSON, so it was left alone. Fix it and try again.") from exc
        if not isinstance(data, dict) or not isinstance(data.setdefault("mcpServers", {}), dict):
            raise ValueError(f"{path} has an unexpected layout, so it was left alone.")
        loaded.append((path, data))
    for path, data in loaded:
        change(data["mcpServers"])
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            shutil.copy2(path, path.with_name(path.name + ".switchyard-backup"))
        tmp = path.with_name(path.name + ".switchyard-tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    return [p for p, _ in loaded]


def install(signins: SignIns, files: list[Path] | None = None) -> list[Path]:
    command, *args = program()
    entry = {"command": command, "args": [*args, "desktop", "serve"], "env": signins.program_env()}
    return edit_configs(lambda servers: servers.update(switchyard=entry), files)


def uninstall(files: list[Path] | None = None) -> list[Path]:
    present = [p for p in files or config_files() if p.exists()]
    return edit_configs(lambda servers: servers.pop("switchyard", None), present) if present else []
