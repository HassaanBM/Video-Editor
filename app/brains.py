"""Optional LLM providers: Gemini, Claude, Ollama.

Three things worth knowing about this layer:

1. **It is optional.** Every feature that uses it has a local fallback. The
   default provider is "offline" and the app never contacts anything.
2. **Only text leaves the machine.** The transcript and the proposal list, no
   audio, no video, no file paths. For a 15-minute recording that's roughly
   15 KB. Ollama keeps even that on localhost.
3. **Model names are discovered, not hardcoded.** Every provider can list what
   the key actually has access to, so a renamed model shows up as a dropdown
   rather than a 404 months later.

Transport is stdlib urllib — two JSON POSTs do not justify a dependency.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from .config import Settings, get_secret

TIMEOUT = 90
PROVIDERS = {
    "offline": {
        "label": "None (local rules only)",
        "needs_key": False,
        "help": "Everything runs on this machine. Clip picking uses local "
                "scoring, which is good but blunter than a model.",
    },
    "gemini": {
        "label": "Google Gemini",
        "needs_key": True,
        "key_name": "gemini_api_key",
        "console": "https://aistudio.google.com/apikey",
        "help": "Free tier is generous and this is the recommended option.",
    },
    "claude": {
        "label": "Anthropic Claude",
        "needs_key": True,
        "key_name": "claude_api_key",
        "console": "https://console.anthropic.com/settings/keys",
        "help": "Paid per token. Strong at judging what is worth keeping.",
    },
    "ollama": {
        "label": "Ollama (local models)",
        "needs_key": False,
        "console": "https://ollama.com/download",
        "help": "Runs on this machine, so it stays offline. Needs a few GB of "
                "RAM free while it answers — tight on an 8 GB laptop.",
    },
}


class BrainError(RuntimeError):
    pass


def key_name(provider: str) -> str:
    return str(PROVIDERS.get(provider, {}).get("key_name", ""))


# ------------------------------------------------------------------- http ---

def _request(
    url: str,
    payload: dict | None = None,
    headers: dict | None = None,
    method: str = "POST",
    timeout: int = TIMEOUT,
) -> dict:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url, data=body, method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    last: Exception | None = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8")[:400]
            except Exception:
                pass
            # Rate limits and server hiccups are worth one retry; a bad key is
            # not, and saying so immediately is kinder than a silent wait.
            if exc.code in (429, 500, 502, 503, 504) and attempt == 0:
                last = exc
                time.sleep(2.0)
                continue
            raise BrainError(f"{exc.code} {exc.reason}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise BrainError(f"Could not reach the service: {exc.reason}") from exc
        except TimeoutError as exc:
            raise BrainError("The request timed out.") from exc
    raise BrainError(f"Request failed: {last}")


def extract_json(text: str) -> dict | list:
    """Pull JSON out of a model reply that may be wrapped in prose or fences."""
    if not text:
        raise BrainError("The model returned nothing.")
    cleaned = re.sub(r"^\s*```(?:json)?|```\s*$", "", text.strip(), flags=re.M)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        start = cleaned.find(opener)
        end = cleaned.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(cleaned[start:end + 1])
            except json.JSONDecodeError:
                continue
    raise BrainError(f"Could not read the model's reply as JSON: {text[:200]}")


# ------------------------------------------------------------------ brain ---

@dataclass
class Brain:
    provider: str
    model: str = ""
    api_key: str = ""
    ollama_url: str = "http://127.0.0.1:11434"

    @property
    def ready(self) -> bool:
        if self.provider == "offline" or self.provider not in PROVIDERS:
            return False
        if PROVIDERS[self.provider]["needs_key"] and not self.api_key:
            return False
        return bool(self.model)

    # ------------------------------------------------------------ listing --
    def list_models(self) -> list[str]:
        if self.provider == "gemini":
            data = _request(
                "https://generativelanguage.googleapis.com/v1beta/models"
                f"?key={self.api_key}&pageSize=100",
                method="GET", timeout=30,
            )
            names = []
            for m in data.get("models", []):
                if "generateContent" in (m.get("supportedGenerationMethods") or []):
                    names.append(str(m.get("name", "")).replace("models/", ""))
            return sorted(n for n in names if n)

        if self.provider == "claude":
            data = _request(
                "https://api.anthropic.com/v1/models?limit=100",
                method="GET", timeout=30,
                headers={"x-api-key": self.api_key, "anthropic-version": "2023-06-01"},
            )
            return sorted(str(m.get("id", "")) for m in data.get("data", []) if m.get("id"))

        if self.provider == "ollama":
            data = _request(
                f"{self.ollama_url.rstrip('/')}/api/tags", method="GET", timeout=15
            )
            return sorted(str(m.get("name", "")) for m in data.get("models", []) if m.get("name"))

        return []

    # --------------------------------------------------------- completion --
    def complete(self, system: str, user: str, max_tokens: int = 3000) -> str:
        if self.provider == "gemini":
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{self.model}:generateContent?key={self.api_key}"
            )
            data = _request(url, {
                "system_instruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": {
                    "temperature": 0.2,
                    "maxOutputTokens": max_tokens,
                    "responseMimeType": "application/json",
                },
            })
            candidates = data.get("candidates") or []
            if not candidates:
                reason = (data.get("promptFeedback") or {}).get("blockReason", "")
                raise BrainError(f"Gemini returned no answer{f' ({reason})' if reason else ''}.")
            parts = (candidates[0].get("content") or {}).get("parts") or []
            return "".join(p.get("text", "") for p in parts)

        if self.provider == "claude":
            data = _request(
                "https://api.anthropic.com/v1/messages",
                {
                    "model": self.model,
                    "max_tokens": max_tokens,
                    "temperature": 0.2,
                    "system": system,
                    "messages": [{"role": "user", "content": user}],
                },
                headers={"x-api-key": self.api_key, "anthropic-version": "2023-06-01"},
            )
            blocks = data.get("content") or []
            return "".join(b.get("text", "") for b in blocks if b.get("type") == "text")

        if self.provider == "ollama":
            data = _request(
                f"{self.ollama_url.rstrip('/')}/api/chat",
                {
                    "model": self.model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    "stream": False,
                    "format": "json",
                    "options": {"temperature": 0.2},
                },
                timeout=300,        # a local model on CPU is not quick
            )
            return str((data.get("message") or {}).get("content", ""))

        raise BrainError("No AI provider is configured.")

    def complete_json(self, system: str, user: str, max_tokens: int = 3000):
        return extract_json(self.complete(system, user, max_tokens))


def make_brain(settings: Settings) -> Brain | None:
    provider = settings.llm_provider
    if provider == "offline" or provider not in PROVIDERS:
        return None
    brain = Brain(
        provider=provider,
        model=settings.llm_model,
        api_key=get_secret(key_name(provider)) if key_name(provider) else "",
        ollama_url=settings.ollama_url,
    )
    return brain if brain.ready else None


def describe(settings: Settings) -> dict:
    """What the Setup screen shows. Never includes the key itself."""
    provider = settings.llm_provider
    spec = PROVIDERS.get(provider, PROVIDERS["offline"])
    name = key_name(provider)
    return {
        "provider": provider,
        "model": settings.llm_model,
        "label": spec["label"],
        "needs_key": bool(spec.get("needs_key")),
        "key_set": bool(get_secret(name)) if name else True,
        "ready": make_brain(settings) is not None,
        "providers": {
            pid: {
                "label": p["label"],
                "needs_key": bool(p.get("needs_key")),
                "console": p.get("console", ""),
                "help": p.get("help", ""),
                "key_set": bool(get_secret(p["key_name"])) if p.get("key_name") else True,
            }
            for pid, p in PROVIDERS.items()
        },
    }


def test_connection(settings: Settings, provider: str = "", model: str = "") -> dict:
    """Used by the 'Test' button: list models, then do one tiny round trip."""
    provider = provider or settings.llm_provider
    if provider == "offline":
        return {"ok": True, "models": [], "reply": "Local rules only — nothing to test."}

    brain = Brain(
        provider=provider,
        model=model or settings.llm_model,
        api_key=get_secret(key_name(provider)) if key_name(provider) else "",
        ollama_url=settings.ollama_url,
    )
    if PROVIDERS[provider].get("needs_key") and not brain.api_key:
        return {"ok": False, "error": "No API key saved for this provider yet.", "models": []}

    models = brain.list_models()
    if not brain.model and models:
        brain.model = _pick_default(provider, models)
    if not brain.model:
        return {"ok": False, "error": "No usable models found for this key.", "models": models}

    reply = brain.complete(
        "You reply only with JSON.",
        'Reply with exactly this JSON and nothing else: {"ok": true}',
        max_tokens=100,
    )
    return {"ok": True, "models": models, "model": brain.model, "reply": reply.strip()[:120]}


def _pick_default(provider: str, models: list[str]) -> str:
    """Prefer a small, fast, cheap model — the work here is short and easy."""
    preferences = {
        "gemini": ["flash-lite", "flash"],
        "claude": ["haiku", "sonnet"],
        "ollama": ["llama", "qwen", "mistral", "phi"],
    }
    for hint in preferences.get(provider, []):
        for m in models:
            if hint in m.lower():
                return m
    return models[0] if models else ""
