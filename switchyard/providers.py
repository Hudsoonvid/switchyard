"""Provider catalog.

kind="openai"  -> speaks the OpenAI Chat Completions API (passthrough adapter)
kind="gemini"  -> Google's native Gemini API (translating adapter, needed for
                  "Sign in with Google" OAuth tokens)

auth methods
------------
api_key           paste a key
oauth_openrouter  OpenRouter's official OAuth PKCE flow (issues a key to this app)
oauth_hf          Hugging Face OAuth app with the `inference-api` scope
oauth_google      Google OAuth client with the Gemini API scopes
none              local servers such as Ollama / LM Studio

Sign in is ONLY offered where the provider documents a sign-in flow for
third-party apps that fits a router. See `sign_in_note` for the rest.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    kind: str
    base_url: str
    auth_methods: tuple[str, ...]
    key_url: str = ""
    stream_usage: bool = False          # accepts stream_options.include_usage
    extra_headers: dict[str, str] = field(default_factory=dict)
    key_header: str = "authorization"   # or "x-api-key" (sent in addition to bearer)
    fallback_models: tuple[str, ...] = ()
    sign_in_note: str = ""
    color: str = "#888"
    base_url_editable: bool = False


PROVIDERS: dict[str, Provider] = {
    p.id: p
    for p in [
        Provider(
            id="openrouter",
            name="OpenRouter",
            kind="openai",
            base_url="https://openrouter.ai/api/v1",
            auth_methods=("oauth_openrouter", "api_key"),
            key_url="https://openrouter.ai/settings/keys",
            stream_usage=True,
            extra_headers={"HTTP-Referer": "https://github.com/switchyard-router", "X-Title": "Switchyard"},
            fallback_models=("openrouter/auto",),
            sign_in_note="Official OAuth PKCE: you sign in on openrouter.ai and it issues a key to Switchyard.",
            color="#6d5dfc",
        ),
        Provider(
            id="huggingface",
            name="Hugging Face",
            kind="openai",
            base_url="https://router.huggingface.co/v1",
            auth_methods=("oauth_hf", "api_key"),
            key_url="https://huggingface.co/settings/tokens",
            stream_usage=True,
            sign_in_note="Official OAuth app with the inference-api scope (Inference Providers, billed to your HF account).",
            color="#ffb000",
        ),
        Provider(
            id="google",
            name="Google Gemini",
            kind="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            auth_methods=("oauth_google", "api_key"),
            key_url="https://aistudio.google.com/apikey",
            fallback_models=("gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.5-flash-lite"),
            sign_in_note="Google documents OAuth for the Gemini API. You need your own Google Cloud OAuth client (one-time setup).",
            color="#1a73e8",
        ),
        Provider(
            id="openai",
            name="OpenAI",
            kind="openai",
            base_url="https://api.openai.com/v1",
            auth_methods=("api_key",),
            key_url="https://platform.openai.com/api-keys",
            stream_usage=True,
            fallback_models=("gpt-5", "gpt-5-mini", "gpt-5-nano", "gpt-4.1", "gpt-4o-mini"),
            sign_in_note=(
                "API key only. OpenAI's 'Sign in with ChatGPT' terms forbid apps that give general-purpose API "
                "access to other tools or that split/rotate accounts, which is exactly what a router does."
            ),
            color="#10a37f",
        ),
        Provider(
            id="anthropic",
            name="Anthropic",
            kind="openai",
            base_url="https://api.anthropic.com/v1",
            auth_methods=("api_key",),
            key_url="https://platform.claude.com/settings/keys",
            extra_headers={"anthropic-version": "2023-06-01"},
            key_header="x-api-key",
            fallback_models=("claude-opus-4-1", "claude-sonnet-4-5", "claude-haiku-4-5"),
            sign_in_note=(
                "API key only. Anthropic does not allow third-party apps to use Claude.ai / Pro / Max sign-in; "
                "developers must use Console API keys."
            ),
            color="#d97757",
        ),
        Provider(
            id="groq", name="Groq", kind="openai", base_url="https://api.groq.com/openai/v1",
            auth_methods=("api_key",), key_url="https://console.groq.com/keys", stream_usage=True,
            fallback_models=("llama-3.3-70b-versatile", "llama-3.1-8b-instant"),
            sign_in_note="API key only (no third-party sign-in flow).", color="#f55036",
        ),
        Provider(
            id="mistral", name="Mistral", kind="openai", base_url="https://api.mistral.ai/v1",
            auth_methods=("api_key",), key_url="https://console.mistral.ai/api-keys",
            fallback_models=("mistral-large-latest", "mistral-small-latest", "codestral-latest"),
            sign_in_note="API key only (no third-party sign-in flow).", color="#fa520f",
        ),
        Provider(
            id="xai", name="xAI", kind="openai", base_url="https://api.x.ai/v1",
            auth_methods=("api_key",), key_url="https://console.x.ai", stream_usage=True,
            fallback_models=("grok-4", "grok-3-mini"),
            sign_in_note="API key only (no third-party sign-in flow).", color="#222222",
        ),
        Provider(
            id="deepseek", name="DeepSeek", kind="openai", base_url="https://api.deepseek.com/v1",
            auth_methods=("api_key",), key_url="https://platform.deepseek.com/api_keys", stream_usage=True,
            fallback_models=("deepseek-chat", "deepseek-reasoner"),
            sign_in_note="API key only (no third-party sign-in flow).", color="#4d6bfe",
        ),
        Provider(
            id="together", name="Together AI", kind="openai", base_url="https://api.together.xyz/v1",
            auth_methods=("api_key",), key_url="https://api.together.ai/settings/api-keys", stream_usage=True,
            sign_in_note="API key only (no third-party sign-in flow).", color="#0f6fff",
        ),
        Provider(
            id="fireworks", name="Fireworks", kind="openai", base_url="https://api.fireworks.ai/inference/v1",
            auth_methods=("api_key",), key_url="https://fireworks.ai/account/api-keys", stream_usage=True,
            sign_in_note="API key only (no third-party sign-in flow).", color="#6720ff",
        ),
        Provider(
            id="cerebras", name="Cerebras", kind="openai", base_url="https://api.cerebras.ai/v1",
            auth_methods=("api_key",), key_url="https://cloud.cerebras.ai", stream_usage=True,
            sign_in_note="API key only (no third-party sign-in flow).", color="#f05a28",
        ),
        Provider(
            id="ollama", name="Ollama (local)", kind="openai", base_url="http://localhost:11434/v1",
            auth_methods=("none",), sign_in_note="Runs on your own machine, nothing to sign in to.",
            color="#999999", base_url_editable=True,
        ),
        Provider(
            id="custom", name="Any OpenAI-compatible API", kind="openai", base_url="",
            auth_methods=("api_key", "none"),
            sign_in_note="Point it at any OpenAI-compatible base URL (LM Studio, vLLM, Azure, your own server).",
            color="#5f6b7a", base_url_editable=True,
        ),
    ]
}


AUTH_LABELS = {
    "api_key": "API key",
    "oauth_openrouter": "Signed in with OpenRouter",
    "oauth_hf": "Signed in with Hugging Face",
    "oauth_google": "Signed in with Google",
    "none": "No auth",
}


def get_provider(provider_id: str) -> Provider:
    try:
        return PROVIDERS[provider_id]
    except KeyError as exc:
        raise ValueError(f"Unknown provider '{provider_id}'. Known: {', '.join(PROVIDERS)}") from exc


def base_url_for(account: dict) -> str:
    prov = get_provider(account["provider"])
    return (account.get("meta", {}).get("base_url") or prov.base_url).rstrip("/")
