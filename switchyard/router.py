"""Routing: turn a requested model name into an ordered list of (account, model) attempts.

Model name syntax (all of these work in any OpenAI client):

    auto                       auto router picks a tier and the best model you have
    auto:fast | auto:smart | auto:cheap | auto:code | auto:vision | auto:long | auto:balanced
    openai/gpt-5               that model, on ANY of your OpenAI accounts
    gpt-5                      that model on any account that has it (OpenAI direct, OpenRouter, ...)
    @personal/openai/gpt-5     pin to the account labelled "personal"
    #business/auto             only accounts tagged "business" (works with any of the above)
    claude / gpt / gemini      built-in aliases (edit or add more in Settings)

Strategies for picking between accounts that can serve the same model:
    priority     lowest priority number first, others are fallbacks (default)
    round_robin  take turns
    least_spend  the account that spent the least this month goes first
    fastest      lowest recent latency first
    weighted     random, weighted by each account's weight
"""

from __future__ import annotations

import calendar
import fnmatch
import itertools
import random
import time
from dataclasses import dataclass, field
from typing import Any

from . import autoroute
from .db import Database
from .providers import PROVIDERS, get_provider

STRATEGIES = ("priority", "round_robin", "least_spend", "fastest", "weighted")

DEFAULT_ALIASES: dict[str, list[str]] = {
    "claude": ["anthropic/claude-*sonnet*", "openrouter/anthropic/claude-*sonnet*"],
    "claude-opus": ["anthropic/claude-*opus*", "openrouter/anthropic/claude-*opus*"],
    "claude-haiku": ["anthropic/claude-*haiku*", "openrouter/anthropic/claude-*haiku*"],
    "gpt": ["openai/gpt-5", "openrouter/openai/gpt-5"],
    "gpt-mini": ["openai/gpt-5-mini*", "openrouter/openai/gpt-5-mini*"],
    "gemini": ["google/gemini-*pro*", "openrouter/google/gemini-*pro*"],
    "gemini-flash": ["google/gemini-*flash", "google/gemini-*flash*", "openrouter/google/gemini-*flash*"],
    "grok": ["xai/grok-4*", "openrouter/x-ai/grok-*"],
    "deepseek": ["deepseek/deepseek-chat*", "openrouter/deepseek/*"],
    "local": ["ollama/*"],
}


def month_start(now: float | None = None) -> float:
    t = time.gmtime(now or time.time())
    return float(calendar.timegm((t.tm_year, t.tm_mon, 1, 0, 0, 0)))


@dataclass
class Attempt:
    account: dict
    model: str            # model id as the provider knows it
    target: str           # provider/model
    reason: str


@dataclass
class RoutePlan:
    requested: str
    attempts: list[Attempt] = field(default_factory=list)
    reason: str = ""
    tier: str | None = None
    skipped: list[str] = field(default_factory=list)

    def explain(self) -> dict[str, Any]:
        return {
            "requested": self.requested,
            "reason": self.reason,
            "tier": self.tier,
            "attempts": [
                {"account": a.account["label"], "provider": a.account["provider"], "model": a.model,
                 "why": a.reason} for a in self.attempts
            ],
            "skipped": self.skipped,
        }


class RouteError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class Router:
    def __init__(self, db: Database):
        self.db = db
        self._rr = itertools.count()

    # -------------------------------------------------------------- settings
    def settings(self) -> dict[str, Any]:
        return {
            "strategy": self.db.get_setting("strategy", "priority"),
            "aliases": {**DEFAULT_ALIASES, **(self.db.get_setting("aliases", {}) or {})},
            "fallbacks": self.db.get_setting("fallbacks", {}) or {},
            "tiers": {**autoroute.DEFAULT_TIERS, **(self.db.get_setting("tiers", {}) or {})},
            "max_attempts": int(self.db.get_setting("max_attempts", 6)),
        }

    # --------------------------------------------------------------- catalog
    def catalog(self, accounts: list[dict]) -> dict[str, list[tuple[dict, str]]]:
        """'provider/model' -> [(account, upstream_model), ...]"""
        out: dict[str, list[tuple[dict, str]]] = {}
        for acc in accounts:
            models = self.db.models_for(acc["id"]) or list(get_provider(acc["provider"]).fallback_models)
            for m in models:
                out.setdefault(f"{acc['provider']}/{m}", []).append((acc, m))
        return out

    # ------------------------------------------------------------ filtering
    def eligible_accounts(self, router_key: dict | None, skipped: list[str]) -> list[dict]:
        accounts = self.db.list_accounts(include_disabled=False)
        allowed_tags = [t for t in ((router_key or {}).get("allowed_tags") or "").split(",") if t]
        ms = month_start()
        out = []
        for acc in accounts:
            if allowed_tags and not set(allowed_tags) & set(acc["tags"]):
                continue
            if acc["monthly_budget"] is not None and acc["monthly_budget"] > 0:
                spent = self.db.spend_since(ms, account_id=acc["id"])
                if spent >= acc["monthly_budget"]:
                    skipped.append(f"{acc['label']}: monthly budget used (${spent:.2f}/${acc['monthly_budget']:.2f})")
                    continue
            out.append(acc)
        return out

    def _order(self, pairs: list[tuple[dict, str]], strategy: str) -> list[tuple[dict, str]]:
        now = time.time()
        if strategy == "round_robin" and pairs:
            k = next(self._rr) % len(pairs)
            pairs = sorted(pairs, key=lambda p: (p[0]["priority"], p[0]["id"]))
            pairs = pairs[k:] + pairs[:k]
        elif strategy == "least_spend":
            ms = month_start()
            pairs = sorted(pairs, key=lambda p: (self.db.spend_since(ms, account_id=p[0]["id"]), p[0]["priority"]))
        elif strategy == "fastest":
            pairs = sorted(pairs, key=lambda p: (p[0]["latency_ewma"] is None, p[0]["latency_ewma"] or 0))
        elif strategy == "weighted":
            pool, ordered = list(pairs), []
            while pool:
                pick = random.choices(pool, weights=[max(1, p[0]["weight"]) for p in pool])[0]
                ordered.append(pick)
                pool.remove(pick)
            pairs = ordered
        else:
            pairs = sorted(pairs, key=lambda p: (p[0]["priority"], p[0]["id"]))
        # accounts cooling down go last (still tried if nothing else works)
        return sorted(pairs, key=lambda p: p[0]["cooldown_until"] > now)

    # ------------------------------------------------------------- resolving
    def plan(self, requested: str, body: dict | None = None, router_key: dict | None = None) -> RoutePlan:
        body = body or {}
        cfg = self.settings()
        plan = RoutePlan(requested=requested)
        name = (requested or "auto").strip()

        # #tag/ prefix
        tag_filter: str | None = None
        if name.startswith("#"):
            tag_filter, _, name = name[1:].partition("/")
            name = name or "auto"
            tag_filter = tag_filter.lower()
        # @label/ prefix
        label_pin: str | None = None
        if name.startswith("@"):
            label_pin, _, name = name[1:].partition("/")
            name = name or "auto"

        accounts = self.eligible_accounts(router_key, plan.skipped)
        if tag_filter:
            accounts = [a for a in accounts if tag_filter in a["tags"]]
        if label_pin:
            accounts = [a for a in accounts if a["label"].lower() == label_pin.lower()]
            if not accounts:
                raise RouteError(404, f"No usable account labelled '{label_pin}' (disabled, over budget, or not allowed for this key).")
        if not accounts:
            raise RouteError(503, "No usable accounts. Connect one in the dashboard (or check budgets / key tags).")

        catalog = self.catalog(accounts)
        keys = list(catalog)
        targets: list[tuple[str, str]] = []  # (target pattern or exact, reason)

        if name == "auto" or name.startswith("auto:"):
            tier = name.split(":", 1)[1] if ":" in name else None
            why = "asked for that tier"
            if not tier:
                tier, why = autoroute.classify(body)
            if tier not in cfg["tiers"]:
                raise RouteError(400, f"Unknown auto tier '{tier}'. Use one of: {', '.join(cfg['tiers'])}")
            plan.tier = tier
            plan.reason = f"auto → {tier} ({why})"
            for m in autoroute.match_patterns(cfg["tiers"][tier], keys, limit=5):
                targets.append((m, f"auto:{tier}"))
        elif name in cfg["aliases"]:
            plan.reason = f"alias '{name}'"
            for m in autoroute.match_patterns(cfg["aliases"][name], keys, limit=4, skip_excluded=False):
                targets.append((m, f"alias {name}"))
        else:
            provider = name.split("/", 1)[0]
            if provider in PROVIDERS and "/" in name:
                plan.reason = f"exact model on {provider} accounts"
                targets.append((name, "exact"))
            else:
                plan.reason = f"any account that has '{name}'"
                hits = [k for k in keys if k.split("/", 1)[1] == name or k.rsplit("/", 1)[-1] == name]
                if not hits:
                    hits = [k for k in keys if fnmatch.fnmatch(k, f"*{name}*") and not autoroute.excluded(k)][:4]
                for k in hits:
                    targets.append((k, "model name match"))

        # configured fallbacks for the primary targets
        for t, _ in list(targets[:2]):
            for fb in cfg["fallbacks"].get(t, []) + cfg["fallbacks"].get(name, []):
                for m in autoroute.match_patterns([fb], keys, limit=1, skip_excluded=False) or [fb]:
                    targets.append((m, f"fallback for {t}"))

        seen: set[tuple[int, str]] = set()
        strategy = cfg["strategy"]
        for target, why in targets:
            provider, _, model = target.partition("/")
            pairs = catalog.get(target)
            if not pairs and provider in PROVIDERS:
                # exact request for a model not in the (possibly stale) catalog: try it anyway
                pairs = [(a, model) for a in accounts if a["provider"] == provider]
            for acc, upstream in self._order(pairs or [], strategy):
                key = (acc["id"], upstream)
                if key in seen:
                    continue
                seen.add(key)
                plan.attempts.append(Attempt(acc, upstream, target, why))

        allowed_models = [p for p in ((router_key or {}).get("allowed_models") or "").split(",") if p]
        if allowed_models:
            before = len(plan.attempts)
            plan.attempts = [a for a in plan.attempts if any(fnmatch.fnmatch(a.target, p) for p in allowed_models)]
            if before and not plan.attempts:
                raise RouteError(403, "This router key is not allowed to use that model.")

        plan.attempts = plan.attempts[: cfg["max_attempts"]]
        if not plan.attempts:
            raise RouteError(404, f"None of your accounts can serve '{requested}'. Check /v1/models for what you have.")
        return plan

    # ------------------------------------------------------- health updates
    def mark_success(self, account: dict, latency_ms: float) -> None:
        prev = account.get("latency_ewma")
        ewma = latency_ms if prev is None else 0.7 * prev + 0.3 * latency_ms
        self.db.update_account(account["id"], latency_ewma=ewma, cooldown_until=0, last_error=None)

    def mark_failure(self, account: dict, message: str, cooldown: float) -> None:
        self.db.update_account(account["id"], cooldown_until=time.time() + cooldown, last_error=message[:400])
