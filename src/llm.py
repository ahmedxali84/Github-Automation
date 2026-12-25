"""The AI behind gitauto: Groq and/or Gemini, whichever has a key in .env.

Every user brings their own key. With both keys, the next model takes over when one reaches its limit.
"""
import json
import re
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import groq
import httpx
from groq import Groq

from src.github_auth import _setting

# Override with GROQ_MODEL / GEMINI_MODEL in .env.
DEFAULT_MODEL = "openai/gpt-oss-120b"
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
# Free models that can call tools; limits count per model, so they take over from each other
GROQ_MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"]
GEMINI_MODELS = ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
KEY_PAGES = {"groq": "https://console.groq.com/keys", "gemini": "https://aistudio.google.com/apikey"}
NAMES = {"groq": "Groq", "gemini": "Gemini"}
MAX_WAIT = 30  # seconds; a minute limit is worth waiting for, a day limit is not
TRIES = 3


class AIError(RuntimeError):
    """An AI call failed. kind: "key", "limit", "network", "server" or "other"."""

    def __init__(self, kind: str, provider: str, message: str, status_code: Optional[int] = None,
                 retry_after: float = 60.0):
        super().__init__(message)
        self.kind, self.provider, self.status_code, self.retry_after = kind, provider, status_code, retry_after

    @property
    def daily(self) -> bool:
        text = str(self).lower()
        return self.kind == "limit" and ("per day" in text or "perday" in text)


# ---------------------------------------------------------------------------
# Keys and models
# ---------------------------------------------------------------------------
def provider_of_key(key: str) -> Optional[str]:
    if key.startswith("gsk_"):
        return "groq"
    return "gemini" if key.startswith(("AIza", "AQ.")) else None


def providers() -> List[str]:
    """The providers with a key; AI_PROVIDER in .env says which one goes first."""
    found = [p for p in ("groq", "gemini") if _setting(f"{p.upper()}_API_KEY")]
    first = (_setting("AI_PROVIDER") or "").strip().lower()
    return sorted(found, key=lambda p: p != first)


def models() -> List[Tuple[str, str]]:
    """(provider, model) in the order they are tried."""
    order = []
    for provider in providers():
        chosen = get_model() if provider == "groq" else _setting("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL
        known = GROQ_MODELS if provider == "groq" else GEMINI_MODELS
        order += [(provider, chosen)] + [(provider, m) for m in known if m != chosen]
    return order


def active_model() -> str:
    """The model that is asked first, or "" without any key."""
    return next((model for _, model in models()), "")


def get_model() -> str:
    """The Groq model."""
    return _setting("GROQ_MODEL") or DEFAULT_MODEL


def get_client() -> Groq:
    api_key = _setting("GROQ_API_KEY")
    if not api_key:
        raise RuntimeError(
            "GROQ_API_KEY not set. Get a free key at https://console.groq.com/keys "
            "and add a line GROQ_API_KEY=... to the .env file."
        )
    # Retries cover Groq's free-tier rate limits (HTTP 429).
    return Groq(api_key=api_key, max_retries=5)


# ---------------------------------------------------------------------------
# One call to one model
# ---------------------------------------------------------------------------
def _ask_groq(model: str, messages: list, options: Dict[str, Any]) -> Any:
    # Groq does not know the extra fields Gemini adds to tool calls
    plain = [{**m, "tool_calls": [{k: v for k, v in c.items() if k != "extra_content"} for c in m["tool_calls"]]}
             if m.get("tool_calls") else m for m in messages]
    try:
        client = get_client().with_options(max_retries=0)
        return client.chat.completions.create(model=model, messages=plain, **options).choices[0].message
    except groq.APIStatusError as exc:
        kind = {401: "key", 413: "limit", 429: "limit"}.get(exc.status_code,
                                                           "server" if exc.status_code >= 500 else "other")
        try:
            wait = float(exc.response.headers.get("retry-after", ""))
        except ValueError:
            wait = 60.0
        raise AIError(kind, "groq", str(exc), exc.status_code, wait) from exc
    except groq.APIConnectionError as exc:
        raise AIError("network", "groq", str(exc)) from exc


def _for_gemini(message: Dict[str, Any]) -> Dict[str, Any]:
    """Gemini 3 wants its "thought signature" back with every tool call. Calls made by another model have none;
    for those Google documents this placeholder."""
    if not message.get("tool_calls"):
        return message
    placeholder = {"google": {"thought_signature": "skip_thought_signature_validator"}}
    calls = [c if c.get("extra_content") else {**c, "extra_content": placeholder} for c in message["tool_calls"]]
    return {**message, "content": message.get("content") or None, "tool_calls": calls}


def _ask_gemini(model: str, messages: list, options: Dict[str, Any]) -> Any:
    body = {"model": model, "messages": [_for_gemini(m) for m in messages], **options}
    body["max_tokens"] = max(body["max_tokens"], 8000)  # Gemini's thinking counts too
    try:
        response = httpx.post(GEMINI_URL, json=body, timeout=120.0,
                              headers={"Authorization": f"Bearer {_setting('GEMINI_API_KEY')}"})
    except httpx.HTTPError as exc:
        raise AIError("network", "gemini", str(exc) or type(exc).__name__) from exc
    if response.status_code != 200:
        text, status = response.text, response.status_code
        if status in (401, 403) or "api key" in text.lower():
            kind = "key"
        else:
            kind = "limit" if status == 429 else "server" if status >= 500 else "other"
        delay = re.search(r'"retryDelay":\s*"([\d.]+)s"', text)
        raise AIError(kind, "gemini", f"Error code: {status} - {text[:1500]}", status,
                      float(delay[1]) if delay else 60.0)
    try:
        message = response.json()["choices"][0]["message"]
    except (ValueError, LookupError, TypeError) as exc:
        raise AIError("server", "gemini", "Gemini sent an empty answer") from exc
    calls = [SimpleNamespace(id=c.get("id") or f"call_{n}", extra_content=c.get("extra_content"),
                             function=SimpleNamespace(**{k: c["function"].get(k) for k in ("name", "arguments")}))
             for n, c in enumerate(message.get("tool_calls") or [])]
    return SimpleNamespace(content=message.get("content"), tool_calls=calls or None)


# ---------------------------------------------------------------------------
# Asking, with the next model as a stand-in
# ---------------------------------------------------------------------------
def _ask(messages: list, **options: Any) -> Tuple[Any, str]:
    """The answer and the model that gave it."""
    chain = models()
    if not chain:
        raise RuntimeError("No AI key set. Add GROQ_API_KEY=... (https://console.groq.com/keys) or GEMINI_API_KEY=... "
                           "(https://aistudio.google.com/apikey) to the .env file.")
    for last_round in (False, True):
        errors: List[AIError] = []
        for provider, model in chain:
            if any(e.kind in ("key", "network") and e.provider == provider for e in errors):
                continue  # its other models would fail the same way
            ask = _ask_groq if provider == "groq" else _ask_gemini
            for attempt in range(TRIES):
                try:
                    return ask(model, messages, options), model
                except AIError as exc:
                    # Broken connections and malformed tool calls usually work on a new try
                    again = exc.kind in ("network", "server") or (
                        exc.status_code == 400 and exc.kind == "other" and "tool" in str(exc).lower())
                    if not again or attempt == TRIES - 1:
                        errors.append(exc)
                        break
                    time.sleep(1 + attempt)
        limits = [e for e in errors if e.kind == "limit"]
        if not limits:
            raise errors[0]
        soonest = min(limits, key=lambda e: (e.daily, e.retry_after))
        if last_round or soonest.daily or soonest.retry_after > MAX_WAIT:
            raise soonest
        time.sleep(soonest.retry_after + 0.5)
    raise AssertionError("unreachable")


def strip_code_fence(text: str) -> str:
    """Remove a ```markdown ... ``` wrapper the model sometimes adds."""
    text = text.strip()
    match = re.fullmatch(r"```[a-zA-Z]*\n(.*)\n```", text, flags=re.DOTALL)
    return match.group(1).strip() if match else text


def chat(system: str, user: str, max_tokens: int = 2048, temperature: float = 0.3) -> str:
    message, _ = _ask([{"role": "system", "content": system}, {"role": "user", "content": user}],
                      temperature=temperature, max_tokens=max_tokens)
    return strip_code_fence(message.content or "")


def chat_with_tools(messages: list, tools: list, max_tokens: int = 2000) -> Tuple[Any, str]:
    """One turn of a tool-calling conversation: the assistant message and the model that wrote it."""
    return _ask(messages, tools=tools, tool_choice="auto", temperature=0.2, max_tokens=max_tokens)


def parse_json(text: str) -> Any:
    """Parse a JSON object from an LLM answer, tolerating ``` fences and stray prose around it."""
    text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text.strip())
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if not match:
            raise RuntimeError(f"The AI answer was not JSON.\nRaw output: {text}") from None
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"The AI answer was not valid JSON: {exc}\nRaw output: {text}") from exc
