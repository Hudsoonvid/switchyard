# 🚂 Switchyard

**Your own OpenRouter, for your own accounts.** Open source and free AI routing.

Switchyard is a self-hosted AI router. You connect the AI accounts you already pay for (your personal OpenAI key, your business Anthropic key, your OpenRouter account, your Gemini, whatever) and get **one OpenAI-compatible endpoint** in front of all of them, with:

- 🔀 **Merged accounts**: two OpenAI accounts? They become one pool for `openai/gpt-5`, with failover between them.
- 🔑 **Sign in instead of pasting keys** wherever the provider officially allows it (OpenRouter, Hugging Face, Google Gemini).
- 🎫 **Bring your own subscriptions**: sign in to several Claude and ChatGPT plans from the dashboard and start Claude Code or Codex on whichever one you pick, with a warning at 95% of a limit.
- 🖥️ **Claude Desktop tools**: check plan usage and ask your other models from the desktop app.
- 🧠 **Auto router**: send `model: "auto"` and it picks fast / balanced / smart / code / vision / long-context per request, from the models you actually have.
- 🛟 **Fallbacks**: rate limited, out of credit, provider down, bad token? It quietly moves on to the next account or model. Only failures *before* the first byte, so streams never get spliced.
- 💸 **Per-account spend tracking + budgets**: cap the business account at $50/month and it stops being used at $50.
- 🏷️ **Tags + scoped router keys**: a key that can only ever touch accounts tagged `personal`.
- 📊 **Dashboard**: accounts, live request log, spend charts, playground, route explainer, settings.
- ⌨️ **Full CLI**: everything the dashboard does, from a terminal.
- 🔒 **Encrypted at rest**: keys and tokens are Fernet-encrypted in a local SQLite file. Nothing leaves your machine except the requests you make.

```
   your apps ──► http://localhost:4000/v1  (Bearer sy-…)
                       │
               ┌───────┴────────┐
               │   Switchyard   │  auto router · aliases · strategies · budgets · cooldowns
               └─┬────┬────┬───┬┘
                 │    │    │   │
   OpenAI(biz)  OpenAI(personal)  OpenRouter(signed in)  Gemini(signed in)  Ollama(local) …
```

---

## Contents

1. [Quick start](#quick-start)
2. [Connecting accounts (sign in vs keys)](#connecting-accounts)
   - [Bring your own subscription](#bring-your-own-subscription)
3. [Using it from your apps](#using-it-from-your-apps)
4. [Model names and routing](#model-names-and-routing)
5. [Business vs personal accounts](#business-vs-personal-accounts)
6. [Dashboard tour](#dashboard-tour)
7. [CLI reference](#cli-reference)
8. [API reference](#api-reference)
9. [Configuration](#configuration)
10. [Security notes](#security-notes)
11. [Troubleshooting](#troubleshooting)
12. [Development](#development)

---

## Quick start

Pick one. They all end with the dashboard at **http://localhost:4000**.

**Download (no Python needed)**

Get the file for your system from the [latest release](https://github.com/Hudsoonvid/switchyard/releases/latest). On Windows, double-click `switchyard-windows-x64.exe`: it starts the router and opens the dashboard. Data is saved in `switchyard-data` next to the file. The exe is not code-signed, so Windows SmartScreen may warn you (**More info → Run anyway**). `SHA256SUMS.txt` in the release lets you check the download.

The app keeps itself up to date: each time you start it, it looks for a newer release here, checks the download against `SHA256SUMS.txt` and starts the new version. If a release comes out while it is running, the sidebar shows an **Update** button (it restarts Switchyard, so it waits for you). No internet, or a failed download? It just starts the version you have. The `start` scripts do the same for a git clone on `main`, with a fast-forward `git pull`. Set `SWITCHYARD_AUTO_UPDATE=0` to turn all of this off.

**Terminal (macOS / Linux)**
```sh
./start.sh
```

**Windows**
```powershell
.\start.ps1        # or double-click start.bat
```

**Docker**
```sh
docker compose up -d
docker compose logs switchyard | head -30   # shows your first-run password + router key
```

**Plain pip**
```sh
pip install .
switchyard serve
```

On the first run Switchyard prints (and saves to `data/FIRST_RUN.txt`):

- a **dashboard password**
- a **default router key** (`sy-…`) for your apps

Save both, then change the password in **Settings** (that also deletes `FIRST_RUN.txt`).

Requirements: Python 3.10+ (or Docker). No database server, no Node, no build step.

---

## Connecting accounts

Every account gets a **label** (`personal`, `business`, …), optional **tags**, a **priority** (lower goes first) and an optional **monthly budget**.

### Who supports sign-in (researched December 2026)

| Provider | How you connect | Why |
|---|---|---|
| **OpenRouter** | ✅ **Sign in** (zero setup) | OpenRouter's official [OAuth PKCE flow](https://openrouter.ai/docs/guides/overview/auth/oauth) is built for exactly this: you sign in on openrouter.ai, approve, and it issues a key straight to Switchyard. |
| **Hugging Face** | ✅ **Sign in** (one-time app setup) | [Hugging Face OAuth apps](https://huggingface.co/docs/hub/oauth) can request the `inference-api` scope ("make inference requests to Inference Providers on behalf of the user"). Tokens refresh automatically. |
| **Google Gemini** | ✅ **Sign in** (one-time Google Cloud setup) or API key | Google documents [OAuth for the Gemini API](https://ai.google.dev/gemini-api/docs/oauth). You bring your own OAuth client. |
| **OpenAI** | 🔑 API key (Codex can also [bring its own ChatGPT sign-in](#bring-your-own-subscription)) | OpenAI does have "Sign in with ChatGPT", but its [terms](https://openai.com/policies/sign-in-with-chatgpt-terms/) forbid apps that "provide general-purpose API access for other tools" or that enable "splitting usage, rotating accounts", which is literally what a router is. So Switchyard doesn't use it. Use a [platform API key](https://platform.openai.com/api-keys). |
| **Anthropic** | 🔑 API key (Claude Code can also [bring its own Claude sign-in](#bring-your-own-subscription)) | Anthropic [does not allow](https://code.claude.com/docs/en/legal-and-compliance) third-party apps to use Claude.ai / Pro / Max sign-in or session tokens; developers must use [Console API keys](https://platform.claude.com/). |
| Groq, Mistral, xAI, DeepSeek, Together, Fireworks, Cerebras | 🔑 API key | No third-party sign-in flow exists. |
| Ollama / LM Studio / vLLM / anything OpenAI-compatible | 🏠 base URL (+ optional key) | Runs wherever you point it. |

> Switchyard deliberately never scrapes consumer chat logins (ChatGPT web, Claude.ai) to power an API. Those break the providers' terms and get accounts banned.

### Bring your own subscription

#### Sign in to several Claude and ChatGPT accounts

You need [Claude Code](https://code.claude.com/docs/en/setup) and/or Codex installed on the machine that runs Switchyard, because they do the signing in:

```sh
npm install -g @anthropic-ai/claude-code @openai/codex --allow-scripts=@anthropic-ai/claude-code
```

**Dashboard:** Accounts → **Sign in with Claude** or **Sign in with ChatGPT** → name it (`personal`, `work`) → approve in the browser. Do it again for the next account.

> For the second account of the same kind, open the sign-in link in a **private window**. Your normal browser is still signed in to the first account and would connect that one twice.

**Terminal:**

```sh
switchyard signin claude personal
switchyard signin claude work
switchyard signin chatgpt personal
switchyard signin chatgpt work
switchyard signins                   # who is signed in, and how much of each plan is used
switchyard test-subscriptions        # one tiny real message on each
```

Start a session on the account you want (Switchyard must be running). Anything after the name goes to the CLI:

```sh
switchyard run claude work
switchyard run chatgpt personal exec "explain this repo"
```

The dashboard also shows a start command for each account that works from any folder.

**Swap accounts mid-project.** Both accounts stay signed in, so there's nothing to log in to again. Close your session, then in the same folder:

```sh
switchyard switch                    # shows your accounts and their usage, you pick
switchyard switch claude personal    # or name it
```

The new session opens in that folder with the conversation so far: your messages, the replies and a one-line note per tool call, cut to about 15,000 tokens (your first message and the newest part are kept). It reads that, sums up where you are and waits for you. This also works between Claude and ChatGPT. It is a text handoff, not the original session, so tool output and undo history stay behind. The other account gets to see that conversation, so think twice between work and personal.

It finds sessions started with `switchyard run` (or the start commands in the dashboard), not ones from plain `claude` or `codex`.

How it works: each account gets its own config folder in `data/profiles/`, the method Claude Code [documents](https://code.claude.com/docs/en/authentication) for several accounts. The official CLI signs in and keeps the token; Switchyard doesn't read or store it. Each profile starts fresh, so settings from your normal `~/.claude` or `~/.codex` don't carry over. Signing out deletes the profile, including its session history.

**The 95% warning.** Claude and ChatGPT report plan usage with every answer. At 95% of a limit, the dashboard and `switchyard run` tell you. Switchyard does **not** switch accounts for you: automatically rotating plans to get around limits breaks OpenAI's terms, and Anthropic's limits assume ordinary individual use. Automatic failover is for your API-key accounts.

Not available in Docker, since the container has no browser or CLIs. Use the manual setup below there.

#### Claude Desktop

```sh
switchyard desktop install
```

Then quit Claude Desktop completely and reopen it. It stays signed in as usual and gets three tools: `plan_usage`, `list_models` and `ask_model` (sends a prompt to any model on your **API accounts**, which costs API credit). Undo with `switchyard desktop uninstall`. Your chats in Claude Desktop itself don't go through Switchyard.

#### Manual setup, one account

Same idea as OpenRouter's [bring your own subscription](https://openrouter.ai/docs/cookbook/coding-agents/bring-your-own-subscription). The router does **not** hold your sign-in. Claude Code or Codex signs in as usual and sends its own token; the router forwards it to the provider, so the request counts against your plan. Switchyard never stores or logs the token.

The router key goes in `x-api-key`, because `Authorization` already carries your sign-in.

**Claude Code** (`~/.claude/settings.json`, then run `/login` with your claude.ai account):

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://localhost:4000/anthropic",
    "ANTHROPIC_CUSTOM_HEADERS": "x-api-key: sy-YOUR-ROUTER-KEY"
  }
}
```

Remove `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and `apiKeyHelper` if you have them, or they replace the subscription.

**Codex** (`~/.codex/config.toml`, after `codex login` with ChatGPT):

```toml
model_provider = "switchyard"

[model_providers.switchyard]
name = "Switchyard"
base_url = "http://localhost:4000/codex"
wire_api = "responses"
requires_openai_auth = true
http_headers = { "x-api-key" = "sy-YOUR-ROUTER-KEY" }
```

Keep these files in your home folder, never in a repository.

**Check that it works** with your own sign-ins (sends one short message per CLI, edits no config):

```sh
switchyard test-subscriptions
```

With the downloaded exe: `.\switchyard-windows-x64.exe test-subscriptions`.

What you get: the request log with token counts, router key limits (requests per minute, allowed models) and revocable keys. Cost shows as $0 because your plan pays.

What you don't get: auto routing, failover or pooling for these requests, and they can't be used through `/v1` by other apps. When your plan hits its limit, you see the provider's limit message.

**Read before sharing your server:** this is for your own subscription on your own machine. Anthropic [says](https://code.claude.com/docs/en/legal-and-compliance) third parties may not route requests through Pro or Max credentials on behalf of their users, or intermediate their session tokens. Claude Code [documents](https://code.claude.com/docs/en/llm-gateway) sending a subscription login through a gateway, but don't host this for other people, and it's your account at risk if a provider disagrees.

### Sign in with OpenRouter (easiest)

Dashboard → **Accounts** → **OpenRouter** tile → fill label/tags → **Sign in with OpenRouter**. You land back on the dashboard connected. Or from a terminal:

```sh
switchyard connect openrouter --label personal --tags personal
switchyard connect openrouter --label phone --headless     # no browser on this box: copy/paste a code
```

Tip: inside OpenRouter you can also add your own provider keys ("BYOK"), so one OpenRouter sign-in can already reach a lot.

### Sign in with Hugging Face

One-time setup (2 minutes, free):

1. Go to **https://huggingface.co/settings/applications/new**
2. Name: `Switchyard` · Homepage: anything · Scopes: tick **openid**, **profile**, **inference-api**
3. Redirect URL: `http://localhost/oauth/huggingface/callback`
   (HF accepts any port on `localhost` when you register it without one, so this covers the dashboard on :4000 *and* the CLI)
   If you run Switchyard on a real domain, also add `https://your.domain/oauth/huggingface/callback`.
4. Copy the **Client ID** (you can delete the secret to make it a public PKCE app, or paste both).
5. Dashboard → Accounts → Hugging Face tile → paste Client ID → **Sign in with Hugging Face**.

Usage is billed to your Hugging Face account (Inference Providers). Models look like `huggingface/meta-llama/Llama-3.1-8B-Instruct`.

### Sign in with Google (Gemini)

Honest heads-up: Google's own docs call this OAuth setup "appropriate for a testing environment". It works great for personal use, with two quirks: you'll see a "Google hasn't verified this app" screen (it's *your* app, click through), and while the OAuth app is in **Testing** mode Google expires refresh tokens after about 7 days, so you re-sign-in weekly. If that bugs you, an [AI Studio API key](https://aistudio.google.com/apikey) works forever.

1. https://console.cloud.google.com → create/pick a project → note the **Project ID**
2. **APIs & Services → Library** → enable **Generative Language API**
3. **OAuth consent screen** → External → add yourself as a **test user**
4. **Credentials → Create credentials → OAuth client ID → Desktop app** (for localhost).
   For a server on a domain, use **Web application** and add `https://your.domain/oauth/google/callback`.
5. Paste the Client ID + Client secret in the dashboard (Accounts → Google Gemini tile), fill the Project ID, **Sign in with Google**.

CLI: `switchyard connect google --label personal-gemini --project-id my-proj` (uses `127.0.0.1` loopback, which Desktop clients always accept).

### API keys

```sh
switchyard add-key openai --label business --tags business --priority 1 --budget 50
switchyard add-key anthropic --label personal-claude --tags personal
switchyard add-key custom --label lmstudio --base-url http://localhost:1234/v1
switchyard add-key ollama --label local --base-url http://localhost:11434/v1   # docker: http://host.docker.internal:11434/v1
```

Leave out `--key` and you'll be prompted with hidden input (keeps keys out of shell history). Adding an account immediately lists its models as a connection test. **Listing models is free**, so testing never spends money.

---

## Using it from your apps

Base URL: `http://localhost:4000/v1` · API key: a router key (`sy-…`).

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:4000/v1", api_key="sy-...")
r = client.chat.completions.with_raw_response.create(
    model="auto",
    messages=[{"role": "user", "content": "yo"}],
)
print(r.parse().choices[0].message.content)
print("paid by:", r.headers["x-switchyard-account"])
```

```js
import OpenAI from "openai";
const client = new OpenAI({ baseURL: "http://localhost:4000/v1", apiKey: "sy-..." });
const r = await client.chat.completions.create({ model: "auto:smart", messages: [{ role: "user", content: "yo" }] });
```

```sh
curl http://localhost:4000/v1/chat/completions -H "Authorization: Bearer sy-..." \
  -H "Content-Type: application/json" -d '{"model":"claude","messages":[{"role":"user","content":"yo"}]}' -i
```

Most tools (Cursor, Continue, Open WebUI, aider, LibreChat, SillyTavern, Raycast, …) have an "OpenAI-compatible" or "custom base URL" setting. Or set env vars:

```sh
OPENAI_BASE_URL=http://localhost:4000/v1
OPENAI_API_KEY=sy-...
```

Supported endpoints: `POST /v1/chat/completions` (streaming, tools, images, JSON mode), `POST /v1/completions`, `POST /v1/embeddings`, `GET /v1/models`.

Every response tells you what happened:

| Header | Example |
|---|---|
| `x-switchyard-account` | `personal` |
| `x-switchyard-provider` | `openai` |
| `x-switchyard-model` | `gpt-5-mini` |
| `x-switchyard-route` | `auto → fast (short simple message)` |
| `x-switchyard-attempts` | `2` (the first account failed over) |

---

## Model names and routing

| You send | What happens |
|---|---|
| `auto` | Auto router classifies the request and picks a tier |
| `auto:fast` `auto:cheap` `auto:balanced` `auto:smart` `auto:code` `auto:vision` `auto:long` | Force a tier |
| `openai/gpt-5` | That model, on **any** of your OpenAI accounts, failing over between them |
| `gpt-5` | That model **anywhere** you have it (OpenAI direct, or `openai/gpt-5` via OpenRouter) |
| `@personal/openai/gpt-5` | Pinned to the account labelled `personal` |
| `#business/auto` | Only accounts tagged `business` (combine with anything) |
| `claude` `claude-opus` `claude-haiku` `gpt` `gpt-mini` `gemini` `gemini-flash` `grok` `deepseek` `local` | Built-in aliases (add your own in Settings) |
| `openrouter/openrouter/auto` | OpenRouter's own auto router, if you want theirs |

### The auto router

It looks at the request (no extra AI call, so no extra cost or latency):

| Tier | Triggered by |
|---|---|
| `vision` | any image in the messages |
| `long` | very long prompts (~60k+ tokens) |
| `code` | code blocks, stack traces, `def`/`function`/`class`, "refactor", "bug", file extensions… |
| `smart` | proofs, "step by step", analysis, planning, trade-offs, `reasoning_effort: high`… |
| `fast` | short simple messages |
| `balanced` | everything else, and anything using tools |

Each tier is an ordered list of globs like `anthropic/claude-*sonnet*` matched against the **live** model lists of your accounts (newest version wins within a pattern, previews and TTS/audio/image/embedding models are skipped). New models show up without editing anything. Override tiers in **Settings**. Use the **Route explainer** (or `switchyard route auto "your prompt"`) to see exactly what it would do, for free.

### Picking between accounts (strategies)

When several accounts can serve the same model:

| Strategy | Behaviour |
|---|---|
| `priority` (default) | lowest priority number first; others are hot backups |
| `round_robin` | take turns |
| `least_spend` | the account that spent least this month goes first |
| `fastest` | lowest recent latency (EWMA) first |
| `weighted` | random, weighted by each account's `weight` |

```sh
switchyard strategy least_spend
```

### Failover rules

| Upstream says | Switchyard does |
|---|---|
| 429 rate limit | cool that account down (Retry-After or 45s), try the next |
| 402 out of credit | cool down 15 min, try the next |
| 401/403 | refresh the OAuth token and retry once, else cool down 10 min and move on |
| 5xx / timeout / network | cool down 15s, try the next |
| model not found / not available | skip (no cooldown), try the next |
| context too long | try the next option (maybe a bigger-context model) |
| any other 400 | **stop** and return the error (your request is wrong, no point burning other accounts) |

Cooling-down accounts aren't skipped forever, they just go to the back of the line. Add explicit cross-model fallbacks in Settings:

```json
{ "openai/gpt-5": ["anthropic/claude-*sonnet*", "google/gemini-*pro*"] }
```

---

## Business vs personal accounts

Merging a business and a personal account into one endpoint is easy here, so a quick reality check: **a work/business account may have rules against personal use** (company policy, the business plan's terms, expense rules). That's your call per account. Switchyard gives you the tools to keep them apart cleanly:

```sh
switchyard add-key openai --label business --tags business --budget 50
switchyard add-key openai --label personal --tags personal
switchyard keys create gaming-pc --tags personal       # this key can NEVER touch the business account
switchyard keys create work-laptop --tags business
```

And per request: `#personal/auto` or `@business/openai/gpt-5`. The dashboard shows spend per account and per key, so you can always see who paid for what.

---

## Dashboard tour

| Page | What's there |
|---|---|
| **Overview** | requests, spend, tokens, latency, "saved by fallback", daily spend stacked by account, who's-paying donut, top models, auto-router decisions, spend per key |
| **Accounts** | a card per account: auth type, masked key, tags, priority, month spend vs budget bar, latency, status (ready / cooling down / error), Test (free), Edit, Models, Disable, Remove. Provider tiles to connect more |
| **Router keys** | create scoped keys (tags, model globs, monthly budget, requests/minute), revoke |
| **Playground** | chat through the router with any model name, streaming, shows which account answered and how many attempts it took |
| **Route explainer** | type a model + prompt, see the exact ordered attempt list and anything skipped (budgets etc.). Sends nothing |
| **Request log** | live table (5s refresh): asked for, served by, tokens, cost (exact or estimated), latency, time-to-first-token, attempts, status |
| **Use in your apps** | copy-paste snippets with your URL filled in |
| **Settings** | strategy, max attempts, aliases, fallbacks, auto tiers, price overrides, password |

---

## CLI reference

```
switchyard serve [--host H] [--port P]          run the router + dashboard
switchyard providers                            every provider and how it connects
switchyard signin <claude|chatgpt> <label>      sign in to one more Claude or ChatGPT account
switchyard signins                              list them with status, plan usage and start command
switchyard run <claude|chatgpt> <label> [...]   start Claude Code / Codex on that account
switchyard switch [<claude|chatgpt> <label>]     carry this folder's conversation over to another account
switchyard signout <claude|chatgpt> <label>     sign out and delete that profile
switchyard desktop <install|uninstall>          add or remove the Claude Desktop tools
switchyard test-subscriptions                   try every Claude / ChatGPT sign-in through the router
switchyard connect <openrouter|huggingface|google> [--label L] [--tags T] [--priority N]
                   [--budget USD] [--project-id P] [--headless]
switchyard add-key <provider> [--label] [--tags] [--priority] [--budget] [--base-url] [--key]
switchyard accounts                             list accounts with spend + status
switchyard set <id> [--label] [--tags] [--priority] [--budget] [--enable|--disable]
switchyard remove <id> [-y]
switchyard keys [list]                          router keys
switchyard keys create <name> [--tags] [--models] [--budget] [--rpm]
switchyard keys revoke <id>
switchyard models [filter]                      everything you can reach, and through which accounts
switchyard route <model> ["prompt"]             explain routing (free)
switchyard chat <model> "prompt"                one real streamed request (uses credit)
switchyard usage [--days N]                     spend per account with bars
switchyard strategy <priority|round_robin|least_spend|fastest|weighted>
switchyard refresh-models                       re-list models on every account
switchyard set-password
switchyard doctor                               check DB, decryption, sign-in setup
```

`python -m switchyard …` works too.

---

## Releasing

Bump the version in `switchyard/__init__.py` and `pyproject.toml`, then merge to `main`. The `release` workflow builds and smoke-tests the executables. The release goes out once Windows and Linux are ready, usually within a few minutes. The macOS file is added to it when GitHub has a Mac free, which can take 15 minutes or more. If the macOS job gives up waiting, use **Re-run failed jobs** on that run.

---

## API reference

OpenAI-compatible (router key auth, `Authorization: Bearer sy-…` or `x-api-key`):

- `POST /v1/chat/completions`
- `POST /v1/completions`
- `POST /v1/embeddings`
- `GET  /v1/models` (includes `auto*`, aliases you can reach, and every `provider/model` with the accounts that serve it)
- `GET  /health`

Subscription passthrough (router key in `x-api-key`, your sign-in in `Authorization`): `/anthropic/v1/*` and `/codex/*`.

Admin (dashboard session cookie): `/api/login`, `/api/accounts` (CRUD, `/models` test), `/api/oauth/{provider}/start`, `/api/oauth/complete`, `/oauth/{provider}/callback`, `/api/oauth-clients/{provider}`, `/api/signins`, `/api/plan-warnings`, `/api/keys`, `/api/usage`, `/api/requests`, `/api/settings`, `/api/route`, `/api/playground`, `/api/password`. Interactive docs at `/docs`.

Gemini note: Gemini is reached through its **native** API (so OAuth tokens work), with full translation: system prompts, multi-turn, images (data URLs and http URLs), tools / function calling incl. tool results, `tool_choice`, JSON mode + JSON schema, `reasoning_effort` → thinking budget, streaming and usage.

---

## Configuration

Everything is optional. Copy `.env.example` to `.env`.

| Variable | Default | |
|---|---|---|
| `SWITCHYARD_HOST` | `127.0.0.1` | `0.0.0.0` for LAN access (then put it behind a password-protected network or reverse proxy) |
| `SWITCHYARD_PORT` | `4000` | |
| `SWITCHYARD_DATA_DIR` | `./data` | DB, `master.key`, `FIRST_RUN.txt` |
| `SWITCHYARD_PUBLIC_URL` | auto | set when serving on a domain so sign-in callbacks point there |
| `SWITCHYARD_ADMIN_PASSWORD` | generated | fixed dashboard password |
| `SWITCHYARD_MASTER_KEY` | generated file | encryption key for stored secrets (any passphrase works) |
| `SWITCHYARD_TIMEOUT` | `120` | upstream request timeout, seconds |
| `SWITCHYARD_AUTO_UPDATE` | `1` | `0` stops update checks and automatic updates |
| `SWITCHYARD_LOG_PROMPTS` | `0` | store first 300 chars of prompts in the log |
| `HF_OAUTH_CLIENT_ID` / `_SECRET` | | instead of pasting in the dashboard |
| `GOOGLE_OAUTH_CLIENT_ID` / `_SECRET` | | instead of pasting in the dashboard |

Costs: OpenRouter reports exact cost per request (marked exact). Everything else is estimated from token counts and a price table (`switchyard/pricing.py`, overridable in Settings). Budgets use the same numbers, so treat them as close, not to-the-cent.

---

## Security notes

- Binds to `127.0.0.1` by default. Docker maps `127.0.0.1:4000` only.
- Provider keys and OAuth tokens are encrypted with Fernet. The key lives in `data/master.key` (mode 600) or `SWITCHYARD_MASTER_KEY`. **Back up `data/` as a whole**: the DB is useless without the key and vice versa.
- Router keys are stored as SHA-256 hashes, shown once.
- Dashboard: PBKDF2-hashed password, HMAC-signed HttpOnly session cookie, SameSite=Lax.
- Sign-in uses PKCE + single-use `state` that expires after 15 minutes and is bound to the provider.
- Prompts are not logged unless you turn it on.
- Your real keys never go to your apps; apps only ever see `sy-…` keys you can revoke.

---

## Troubleshooting

| Problem | Fix |
|---|---|
| Lost the dashboard password | `switchyard set-password` |
| `CANNOT DECRYPT` in `switchyard doctor` | `master.key` / `SWITCHYARD_MASTER_KEY` changed. Restore the old one or re-add accounts |
| Account stuck "cooling down" | It hit a limit. Wait, or Accounts → Clear cooldown |
| Hugging Face: "redirect_uri mismatch" | Register exactly `http://localhost/oauth/huggingface/callback` (no port), and open the dashboard via `localhost`, not `127.0.0.1` |
| Google: "redirect_uri mismatch" | Use a **Desktop app** client for localhost, or the CLI `switchyard connect google`. For a domain use a Web client with the exact callback URL |
| Google sign-in stops working after a week | Testing-mode refresh tokens expire after ~7 days. Sign in again, publish the OAuth app, or use an AI Studio key |
| Both Claude (or ChatGPT) sign-ins show the same account | The browser reused the first login. Sign out of one, sign in again with the link in a private window |
| Claude Code: "Unsupported 16-Bit Application" | npm didn't finish installing it. Close every Claude Code window, then `npm install -g @anthropic-ai/claude-code@latest --allow-scripts=@anthropic-ai/claude-code` |
| Claude Code: "Prompt is too long" on the first message, or new models missing from `/model` | Claude Code is out of date. Same command as above |
| `Switchyard is not running` | Start the router first, then `switchyard run …` |
| Ollama from Docker | Base URL `http://host.docker.internal:11434/v1` |
| A model you know exists isn't listed | Accounts → Test (re-lists models), or request it exactly as `provider/model`, which is tried even if not listed |

---

## Development

```sh
pip install -e ".[dev]"
pytest -q
```

The test suite (54 tests) runs entirely against a fake internet (`tests/fake_upstream.py`): every provider, every sign-in flow, failover, budgets, streaming, Gemini translation, encryption. Nothing real is called and nothing is spent.

Project layout:

```
switchyard/
  app.py          FastAPI: /v1, admin API, sign-in callbacks, dashboard
  passthrough.py  forwards Claude Code / Codex requests with their own sign-in
  signins.py      Claude / ChatGPT sign-in profiles: login, status, usage, launching
  handoff.py      turns the last session in a folder into text for another account
  updates.py      checks GitHub for a newer release and swaps the app's file
  desktop.py      MCP server and installer for Claude Desktop
  engine.py       runs a route plan: fallbacks, token refresh, cooldowns, usage logging
  router.py       model name → ordered (account, model) attempts; strategies; aliases
  autoroute.py    request classifier + tier patterns
  oauth.py        OpenRouter / Hugging Face / Google sign-in (PKCE) and refresh
  providers.py    provider catalog + why each one does or doesn't do sign-in
  adapters/       openai_compat.py (passthrough) · gemini.py (native translation)
  pricing.py      cost estimates
  db.py           SQLite schema + queries
  crypto.py       Fernet secret box, password + key hashing
  cli.py          the switchyard command
  static/         dashboard (plain HTML/CSS/JS, no build)
tests/            pytest suite + fake upstream
```

MIT licensed.
