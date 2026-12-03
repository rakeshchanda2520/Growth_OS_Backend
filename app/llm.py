"""Pluggable LLM providers. Add one: a class taking (cfg, model) with `.model` and
`.chat(messages, json_mode) -> str`, registered in PROVIDERS.

The active choice lives in the agency's AI settings (Settings page, stored in the DB) and falls back to env vars
(LLM_PROVIDER, LLM_MODEL, OLLAMA_URL, OPENROUTER_API_KEY, LLM_JUDGE_PROVIDER, LLM_JUDGE_MODEL).
The critic ("judge") can run on a different, stronger model than the writers."""
import json
import logging
import os
import time

import httpx

from . import db

log = logging.getLogger("growth.llm")
DEFAULT_MODEL = {"ollama": "gemma4:e2b", "openrouter": "openai/gpt-4o-mini", "mock": "mock"}
OPENROUTER = "https://openrouter.ai/api/v1"


class Ollama:
    def __init__(self, cfg: dict, model: str):
        self.url, self.model = cfg["ollama_url"].rstrip("/"), model

    def chat(self, messages: list[dict], json_mode: bool = False) -> str:
        body = {"model": self.model, "messages": messages, "stream": False, "think": False, "options": {"temperature": 0.7}}
        if json_mode:
            body["format"] = "json"
        r = httpx.post(f"{self.url}/api/chat", json=body, timeout=600)
        r.raise_for_status()
        return r.json()["message"]["content"]


class OpenRouter:
    def __init__(self, cfg: dict, model: str):
        self.key, self.model = cfg["openrouter_key"], model
        if not self.key:
            raise RuntimeError("OpenRouter needs an API key. Add it in Settings → AI model.")

    def chat(self, messages: list[dict], json_mode: bool = False) -> str:
        body = {"model": self.model, "messages": messages, "temperature": 0.7}
        fallbacks = [m.strip() for m in os.getenv("OPENROUTER_FALLBACKS", "").split(",") if m.strip() and m.strip() != self.model]
        if fallbacks:  # OpenRouter routes to the next model when one is down or rate-limited (free models often are)
            body["models"] = [self.model, *fallbacks]
        if json_mode:
            body["response_format"] = {"type": "json_object"}
            if not any("json" in m["content"] for m in messages):  # OpenAI requires the lowercase word
                body["messages"] = [*messages, {"role": "system", "content": "Respond with valid json only."}]
        for attempt in range(4):  # 429 / "credits ... in-flight" 402 clear once concurrent requests settle
            r = httpx.post(f"{OPENROUTER}/chat/completions", json=body, timeout=300,
                           headers={"Authorization": f"Bearer {self.key}", "X-Title": "Growth OS"})
            transient = r.status_code == 429 or (r.status_code == 402 and "in-flight" in r.text)
            if not transient or attempt == 3:
                break
            log.warning("OpenRouter %s (transient), retrying in %ss", r.status_code, 4 * (attempt + 1))
            time.sleep(4 * (attempt + 1))
        if r.status_code in (401, 403):
            raise RuntimeError("OpenRouter rejected the API key. Check it in Settings → AI model.")
        if r.status_code >= 400:  # surface OpenRouter's own reason (credits, model id, ...); the key is never in it
            try:
                err = r.json().get("error", {})
                raw = (err.get("metadata") or {}).get("raw", "")  # the upstream provider's own message
                reason = " | ".join(filter(None, [err.get("message"), str(raw)])) or r.text
            except ValueError:
                reason = r.text
            raise RuntimeError(f"OpenRouter error {r.status_code} for model {self.model}: {str(reason)[:300]}")
        data = r.json()
        if "choices" not in data:  # OpenRouter can answer 200 with an error body
            raise RuntimeError(f"OpenRouter error for model {self.model}: {str(data.get('error', data))[:300]}")
        return data["choices"][0]["message"]["content"] or ""


class Mock:
    """Offline provider: returns nothing, so every agent uses its template fallback (marked degraded)."""
    def __init__(self, cfg: dict, model: str):
        self.model = "mock"

    def chat(self, messages: list[dict], json_mode: bool = False) -> str:
        return ""


PROVIDERS = {"ollama": Ollama, "openrouter": OpenRouter, "mock": Mock}


def config() -> dict:
    """Env defaults, overridden by what the agency saved in Settings."""
    cfg = {"provider": os.getenv("LLM_PROVIDER", "ollama"), "model": os.getenv("LLM_MODEL", ""),
           "ollama_url": os.getenv("OLLAMA_URL", "http://localhost:11434"),
           "openrouter_key": os.getenv("OPENROUTER_API_KEY", ""),
           "judge_provider": os.getenv("LLM_JUDGE_PROVIDER", ""), "judge_model": os.getenv("LLM_JUDGE_MODEL", "")}
    saved = db.get_setting("llm") or {}
    # empty saved values never override the server's env (saving the form without retyping the key must
    # not wipe an OPENROUTER_API_KEY configured on the host)
    cfg.update({k: v for k, v in saved.items() if k in cfg and v not in (None, "")})
    return cfg


def get_llm(role: str = "writer", cfg: dict | None = None):
    """Built per call (cheap) so a Settings change applies to the very next agent step."""
    cfg = cfg or config()
    name, model = cfg["provider"], cfg["model"] or DEFAULT_MODEL.get(cfg["provider"], "")
    if role == "judge" and (cfg["judge_provider"] or cfg["judge_model"]):
        jname = cfg["judge_provider"] or name
        model = cfg["judge_model"] or (model if jname == name else DEFAULT_MODEL.get(jname, ""))
        name = jname
    if name not in PROVIDERS:
        raise RuntimeError(f"Unknown provider {name!r}; choose from {sorted(PROVIDERS)}")
    return PROVIDERS[name](cfg, model)


def describe(cfg: dict | None = None) -> dict:
    cfg = cfg or config()

    def build(role):
        try:
            return get_llm(role, cfg)
        except RuntimeError:  # e.g. OpenRouter chosen but no key yet
            return None
    w, j = build("writer"), build("judge")
    label = lambda x: f"{type(x).__name__} · {x.model}" if x else "not configured"  # noqa: E731
    return {"provider": type(w).__name__ if w else cfg["provider"], "model": w.model if w else cfg["model"],
            "writer": label(w), "judge": label(j)}


def ollama_models(url: str) -> list[str]:
    try:
        r = httpx.get(f"{url.rstrip('/')}/api/tags", timeout=2)
        return sorted(m["name"] for m in r.json().get("models", []) if "embed" not in m["name"])
    except (httpx.HTTPError, ValueError, KeyError):
        return []


_or_cache: dict = {}


def openrouter_models() -> list[str]:
    """Live model ids from OpenRouter's public catalogue (cached for an hour)."""
    if _or_cache.get("at", 0) > time.time() - 3600:
        return _or_cache["ids"]
    try:
        ids = sorted(m["id"] for m in httpx.get(f"{OPENROUTER}/models", timeout=5).json()["data"])
    except (httpx.HTTPError, ValueError, KeyError):
        return _or_cache.get("ids", [])
    _or_cache.update(at=time.time(), ids=ids)
    return ids


def parse_json(text: str):
    """First JSON value in the text (models wrap JSON in prose or ``` fences)."""
    dec = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch in "{[":
            try:
                return dec.raw_decode(text[i:])[0]
            except ValueError:
                continue
    raise ValueError("no JSON in model output")


def ask_json(system: str, user: str, fallback: dict, role: str = "writer") -> tuple[dict, bool]:
    """Returns (data, ok). ok=False means the template fallback was used -> callers mark output degraded.
    Transport errors propagate: a down model should fail the run loudly, not produce templates."""
    text = get_llm(role).chat([{"role": "system", "content": system}, {"role": "user", "content": user}], json_mode=True)
    try:
        out = parse_json(text)
    except ValueError:
        if text:
            log.warning("unparseable model output, using fallback: %.200s", text)
        return fallback, False
    if not isinstance(out, dict):
        return fallback, False
    return {**fallback, **{k: v for k, v in out.items() if v not in (None, "", [], {})}}, True


if __name__ == "__main__":
    assert parse_json('Sure! ```json\n{"a": [1, 2]}\n```') == {"a": [1, 2]}
    assert parse_json('x {bad} {"ok": true}') == {"ok": True}
    print("llm ok")
