"""Carry on in another account: turn the last session in a folder into a short text file.

Reads the session files Claude Code and Codex already keep on this machine and writes down
who said what. It is plain text rather than a copied session because those are tied to the
account that made them, and because text also works from Claude to ChatGPT and back.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

MAX_CHARS = 60_000  # about 15k tokens
MAX_FILES = 400
# text the CLIs add to the user's side of the conversation themselves
INJECTED = ("<system-reminder>", "<command-", "<local-command-", "<environment_context>", "<user_instructions>",
            "<task-notification>", "<turn_aborted>", "# AGENTS.md instructions", "Caveat: The messages below")


@dataclass
class Session:
    account: dict       # the sign-in row it belongs to
    path: Path
    changed_at: float


def _records(path: Path) -> Iterator[dict]:
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                continue  # the last line can be half written while a session is open
            if isinstance(rec, dict):
                yield rec


def _same_folder(a: str, b: str) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _started_in(path: Path) -> str:
    for n, rec in enumerate(_records(path)):
        payload = rec.get("payload")
        cwd = rec.get("cwd") or (payload.get("cwd") if isinstance(payload, dict) else None)
        if cwd:
            return str(cwd)
        if n > 60:
            break
    return ""


def latest(profiles: list[tuple[dict, Path]], folder: str) -> Session | None:
    """The most recently used session that was started in this folder, on any of these accounts."""
    found = []
    for row, home in profiles:
        pattern = "projects/*/*.jsonl" if row["cli"] == "claude" else "sessions/**/*.jsonl"
        found += [Session(row, p, p.stat().st_mtime) for p in home.glob(pattern)]
    found.sort(key=lambda s: s.changed_at, reverse=True)
    for session in found[:MAX_FILES]:
        if _same_folder(_started_in(session.path), folder) and conversation(session.path):
            return session
    return None


def _short(value, limit: int = 300) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def conversation(path: Path) -> list[tuple[str, str]]:
    """[(who, text)] with tool calls as one-liners. Tool output and hidden reasoning are left out."""
    out: list[tuple[str, str]] = []
    for rec in _records(path):
        if rec.get("isSidechain") or rec.get("isMeta"):
            continue
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        if rec.get("type") in ("user", "assistant"):            # Claude Code
            message = rec.get("message") or {}
        elif rec.get("type") == "response_item":                # Codex
            if payload.get("type") in ("function_call", "custom_tool_call", "local_shell_call"):
                call = payload.get("arguments") or payload.get("input") or payload.get("action") or ""
                out.append(("tool", f"{payload.get('name') or 'shell'}: {_short(call)}"))
                continue
            message = payload if payload.get("type") == "message" else {}
        else:
            continue
        role, content = message.get("role"), message.get("content")
        if role not in ("user", "assistant") or not content:
            continue
        if rec.get("isCompactSummary"):
            out.clear()  # the CLI already summed up everything before this point
        for block in [{"type": "text", "text": content}] if isinstance(content, str) else content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                out.append(("tool", f"{block.get('name')}: {_short(block.get('input') or '')}"))
            elif block.get("type") in ("text", "input_text", "output_text"):
                text = str(block.get("text") or "").strip()
                if text and not (role == "user" and text.startswith(INJECTED)):
                    out.append((role, text))
    return out


def render(session: Session, folder: str) -> str:
    names = {"user": "User", "assistant": "Assistant", "tool": "Tool used"}
    parts = [f"**{names[who]}:** {text}\n" for who, text in conversation(session.path)]
    kept, size = [], 0
    for part in reversed(parts):  # the newest part matters most
        if size + len(part) > MAX_CHARS:
            if not kept:
                kept.append(part[-MAX_CHARS:])
            break
        kept.append(part)
        size += len(part)
    kept.reverse()
    dropped = len(parts) - len(kept)
    if dropped > 0:
        kept = [parts[0][:4000], f"*({dropped - 1} older messages left out)*\n" if dropped > 1 else "", *kept]
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(session.changed_at))
    return (f"# Earlier session in {folder}\n\nLast used {when}. Tool output is left out, so look at the files "
            "themselves for their current state.\n\n" + "\n".join(kept))


def prompt(path: Path) -> str:
    # no quotes or line breaks: on Windows this can pass through cmd.exe
    return (f"Read the file {path} first. It is our conversation so far in this folder, from my previous session. "
            "Check the current state of the files it talks about, tell me in a few lines where we are, "
            "then wait for my next message.")


def read_rule(path: Path) -> str:
    """Claude Code permission rule for reading exactly this file. Drives are written //c/..."""
    full = path.as_posix()
    if full[1:2] == ":":
        full = f"/{full[0].lower()}{full[2:]}"
    return f"Read(/{full})"
