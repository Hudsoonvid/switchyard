"""Cost estimates (USD per 1M tokens: input, output).

These are ESTIMATES for the spend charts and budgets. Prices change; edit
them in the dashboard (Settings -> Price overrides) or in this table. When a
provider returns an exact cost (OpenRouter does), Switchyard uses that instead
and marks the row as exact.

Patterns are fnmatch globs matched against the bare model name (no provider
prefix), first match wins, so put specific patterns before broad ones.
"""

from __future__ import annotations

import fnmatch

DEFAULT_PRICES: list[tuple[str, float, float]] = [
    # OpenAI
    ("gpt-5-nano*", 0.05, 0.40),
    ("gpt-5-mini*", 0.25, 2.00),
    ("gpt-5*", 1.25, 10.00),
    ("gpt-4.1-nano*", 0.10, 0.40),
    ("gpt-4.1-mini*", 0.40, 1.60),
    ("gpt-4.1*", 2.00, 8.00),
    ("gpt-4o-mini*", 0.15, 0.60),
    ("gpt-4o*", 2.50, 10.00),
    ("o4-mini*", 1.10, 4.40),
    ("o3-mini*", 1.10, 4.40),
    ("o3*", 2.00, 8.00),
    ("text-embedding-3-small*", 0.02, 0.0),
    ("text-embedding-3-large*", 0.13, 0.0),
    # Anthropic
    ("claude-*opus*", 15.00, 75.00),
    ("claude-*sonnet*", 3.00, 15.00),
    ("claude-*haiku*", 1.00, 5.00),
    # Google
    ("gemini-*flash-lite*", 0.10, 0.40),
    ("gemini-*flash*", 0.30, 2.50),
    ("gemini-*pro*", 1.25, 10.00),
    # Others
    ("grok-*mini*", 0.30, 0.50),
    ("grok-*", 3.00, 15.00),
    ("deepseek-reasoner*", 0.55, 2.19),
    ("deepseek-*", 0.27, 1.10),
    ("mistral-large*", 2.00, 6.00),
    ("mistral-small*", 0.10, 0.30),
    ("codestral*", 0.30, 0.90),
    ("llama-3.1-8b*", 0.05, 0.08),
    ("*llama*70b*", 0.59, 0.79),
]


def estimate_cost(model: str, prompt_tokens: int, completion_tokens: int,
                  overrides: list[list] | None = None) -> float:
    bare = model.split("/")[-1].lower()
    table = list(overrides or []) + DEFAULT_PRICES
    for pattern, p_in, p_out in table:
        if fnmatch.fnmatch(bare, str(pattern).lower()):
            return (prompt_tokens * float(p_in) + completion_tokens * float(p_out)) / 1_000_000
    return 0.0


def estimate_tokens(text: str) -> int:
    """Rough fallback when a provider does not report usage (about 4 chars per token)."""
    return max(1, len(text) // 4) if text else 0
