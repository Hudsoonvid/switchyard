"""The auto router: look at a request, decide what kind of model it needs.

Tiers
-----
fast      short, simple asks ("what's 2+2", rename this, summarize a line)
balanced  normal chat, tool use, medium prompts
smart     hard reasoning, math, planning, long multi-part asks
code      code, stack traces, diffs, refactors
vision    any image in the request
long      very long prompts (needs a big context window)
cheap     always the cheapest thing that works

Each tier is an ordered list of glob patterns over "provider/model". They are
matched against the LIVE model lists of your connected accounts, so new
models show up without editing anything. Edit tiers in Settings.
"""

from __future__ import annotations

import fnmatch
import re
from typing import Any

DEFAULT_TIERS: dict[str, list[str]] = {
    "fast": [
        "google/gemini-*flash-lite*", "openai/gpt-5-nano*", "anthropic/claude-*haiku*", "groq/*8b*",
        "cerebras/*", "openai/gpt-4.1-nano*", "openai/gpt-4o-mini*", "google/gemini-*flash*",
        "openrouter/*flash*", "openrouter/*haiku*", "openrouter/*mini*", "huggingface/*8b*", "*mini*", "ollama/*",
    ],
    "cheap": [
        "ollama/*", "google/gemini-*flash-lite*", "openai/gpt-5-nano*", "deepseek/deepseek-chat*",
        "groq/*", "openai/gpt-4.1-nano*", "google/gemini-*flash*", "openrouter/*free*", "openrouter/*flash*",
        "huggingface/*", "anthropic/claude-*haiku*", "*mini*",
    ],
    "balanced": [
        "anthropic/claude-*sonnet*", "openai/gpt-5-mini*", "google/gemini-*flash*", "openai/gpt-5*",
        "openrouter/anthropic/claude-*sonnet*", "openrouter/openai/gpt-5*", "openrouter/google/gemini-*flash*",
        "mistral/mistral-large*", "deepseek/deepseek-chat*", "xai/grok-*", "huggingface/*70b*", "*",
    ],
    "smart": [
        "anthropic/claude-*opus*", "openai/gpt-5", "openai/gpt-5-2*", "openai/gpt-5.*", "google/gemini-*pro*",
        "openrouter/anthropic/claude-*opus*", "openrouter/openai/gpt-5*", "openrouter/google/gemini-*pro*",
        "anthropic/claude-*sonnet*", "xai/grok-4*", "deepseek/deepseek-reasoner*", "openai/o3*", "*",
    ],
    "code": [
        "anthropic/claude-*sonnet*", "anthropic/claude-*opus*", "openai/gpt-5*codex*", "openai/gpt-5",
        "openrouter/anthropic/claude-*sonnet*", "google/gemini-*pro*", "mistral/codestral*",
        "deepseek/deepseek-chat*", "openrouter/*coder*", "huggingface/*coder*", "*",
    ],
    "vision": [
        "google/gemini-*flash*", "google/gemini-*pro*", "anthropic/claude-*sonnet*", "openai/gpt-5*",
        "openai/gpt-4o*", "openrouter/google/gemini-*", "openrouter/anthropic/claude-*", "*vision*", "*vl*",
    ],
    "long": [
        "google/gemini-*pro*", "google/gemini-*flash*", "openai/gpt-4.1*", "anthropic/claude-*sonnet*",
        "openrouter/google/gemini-*", "openai/gpt-5*", "*",
    ],
}

# Models that should never be auto-picked for chat.
EXCLUDE = [
    "*tts*", "*audio*", "*-image*", "*image-*", "*imagen*", "*embedding*", "*embed*", "*realtime*",
    "*transcribe*", "*whisper*", "*moderation*", "*dall-e*", "*search-preview*", "*live*", "*veo*",
    "*guard*", "*aqa*", "*computer-use*", "*rerank*", "*sora*",
]

_CODE = re.compile(
    r"```|\bdef |\bclass \w+|function\s*\(|=>|#include|\bimport \w+|\bconst \w+ =|Traceback \(most recent|"
    r"\bstack ?trace\b|\brefactor|\bbug\b|\bcompile|\bregex\b|\bSQL\b|\bTypeError\b|\.py\b|\.js\b|\.ts\b|\.luau?\b|"
    r"\bdiff\b|\bAPI\b|\bendpoint\b|\bfunction\b|\bscript\b",
    re.IGNORECASE,
)
_HARD = re.compile(
    r"\bprove\b|\bproof\b|step[- ]by[- ]step|\bderive\b|\banaly[sz]e\b|\bcompare\b|\bstrategy\b|\bplan\b|"
    r"\barchitecture\b|\bdesign a\b|\boptimi[sz]e\b|\bwhy\b|\btrade-?offs?\b|\bcalculate\b|\bequation\b|"
    r"\btheorem\b|\breason\b|\bthink (hard|carefully)\b|\bin depth\b|\bdetailed\b",
    re.IGNORECASE,
)


def _text_of(content: Any) -> tuple[str, bool]:
    if content is None:
        return "", False
    if isinstance(content, str):
        return content, False
    text, image = [], False
    for p in content:
        if isinstance(p, dict):
            if p.get("type") in ("text", "input_text"):
                text.append(p.get("text", ""))
            elif p.get("type") in ("image_url", "input_image"):
                image = True
    return " ".join(text), image


def classify(body: dict) -> tuple[str, str]:
    """Return (tier, human-readable reason)."""
    msgs = body.get("messages") or []
    all_text, has_image = [], False
    for m in msgs:
        t, img = _text_of(m.get("content"))
        all_text.append(t)
        has_image = has_image or img
    full = "\n".join(all_text)
    last_user = next((_text_of(m.get("content"))[0] for m in reversed(msgs) if m.get("role") == "user"), "")
    approx_tokens = len(full) // 4

    if has_image:
        return "vision", "request contains an image"
    if approx_tokens > 60_000:
        return "long", f"very long prompt (~{approx_tokens:,} tokens)"
    code_hits = len(_CODE.findall(last_user))
    hard_hits = len(_HARD.findall(last_user))
    if code_hits >= 2 or "```" in last_user:
        return "code", f"looks like code ({code_hits} code signals)"
    if hard_hits >= 2 or (hard_hits >= 1 and len(last_user) > 1200) or body.get("reasoning_effort") == "high":
        return "smart", f"looks like hard reasoning ({hard_hits} reasoning signals)"
    if body.get("tools"):
        return "balanced", "request uses tools"
    if len(last_user) < 280 and approx_tokens < 1500 and code_hits == 0 and hard_hits == 0:
        return "fast", "short simple message"
    return "balanced", "normal chat"


def _version_key(name: str) -> tuple:
    nums = [int(n) for n in re.findall(r"\d+", name)[:4]]
    preview_penalty = 1 if re.search(r"preview|exp|beta|alpha", name) else 0
    dated = 1 if re.search(r"\d{4}-\d{2}-\d{2}|\d{8}|-\d{4}$", name) else 0
    return (-preview_penalty, -dated, nums)


def excluded(full_model: str) -> bool:
    low = full_model.lower()
    return any(fnmatch.fnmatch(low, p) for p in EXCLUDE)


def match_patterns(patterns: list[str], catalog: list[str], limit: int = 5, skip_excluded: bool = True) -> list[str]:
    """Pick up to `limit` distinct catalog entries in pattern order, newest version first within a pattern."""
    picked: list[str] = []
    for pat in patterns:
        hits = [m for m in catalog if fnmatch.fnmatch(m.lower(), pat.lower())
                and m not in picked and not (skip_excluded and excluded(m))]
        hits.sort(key=_version_key, reverse=True)
        for h in hits:
            picked.append(h)
            if len(picked) >= limit:
                return picked
    return picked
