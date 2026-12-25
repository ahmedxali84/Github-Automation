"""The AI behind gitauto: Claude, OpenAI, Groq or Gemini, whichever has a key in .env.

Every user brings their own key: a paid one (Claude, OpenAI) or a free one (Groq, Gemini). With several keys the paid
one goes first, and the next takes over when one reaches its limit.
"""
import json
import re
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import groq
import httpx
from groq import Groq

from src.github_auth import _load_env, _setting

# Override with ANTHROPIC_MODEL / OPENAI_MODEL / GROQ_MODEL / GEMINI_MODEL in .env.
DEFAULT_ANTHROPIC_MODEL = "claude-opus-5-6"
DEFAULT_OPENAI_MODEL = "gpt-6.2-sol"
DEFAULT_MODEL = "openai/gpt-oss-120b"
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
# Free models that can call tools; limits count per model, so they take over from each other
GROQ_MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"]
GEMINI_MODELS = ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
OPENAI_URL = "https://api.openai.com/v1/responses"
ANTHROPIC_URL = "https://api.anthropic.com"
PAID = ("anthropic", "openai")
FREE = ("groq", "gemini")
KEY_PAGES = {"anthropic": "https://platform.claude.com/settings/keys", "openai": "https://platform.openai.com/api-keys",
             "groq": "https://console.groq.com/keys", "gemini": "https://aistudio.google.com/apikey"}
NAMES = {"anthropic": "Claude", "openai": "OpenAI", "groq": "Groq", "gemini": "Gemini"}
PAID_MAX_TOKENS = 16_000  # a ceiling, not a cost: the thinking of these models counts too
# Claude models for which the API can let another model answer a request that a safety check stopped by mistake
CLAUDE_WITH_FALLBACK = ("claude-opus-5", "claude-sonnet-5-5", "claude-sonnet-5-6", "claude-fable-5-1", "claude-fable-5-2")
MAX_WAIT = 30  # seconds; a minute limit is worth waiting for, a day limit is not
TRIES = 3


class AIError(RuntimeError):
    """An AI call failed. kind: "key", "credit", "limit", "network", "server" or "other"."""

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
def _paid_setting(name: str) -> Optional[str]:
    """Only from .env: a key that another program put in the environment must not cost the user money here."""
    return _load_env().get(name) or None


def _has_key(provider: str) -> bool:
    name = f"{provider.upper()}_API_KEY"
    return bool(_paid_setting(name) if provider in PAID else _setting(name))


def provider_of_key(key: str) -> Optional[str]:
    if key.startswith("sk-ant-"):
        return "anthropic"
    if key.startswith("sk-") and not key.startswith("sk-or-"):  # sk-or- is OpenRouter
        return "openai"
    if key.startswith("gsk_"):
        return "groq"
    return "gemini" if key.startswith(("AIza", "AQ.")) else None


def providers() -> List[str]:
    """The providers with a key, paid ones first; AI_PROVIDER in .env can put another one first."""
    found = [p for p in PAID + FREE if _has_key(p)]
    first = (_setting("AI_PROVIDER") or "").strip().lower()
    first = "anthropic" if first == "claude" else first
    return sorted(found, key=lambda p: p != first)


def models() -> List[Tuple[str, str]]:
    """(provider, model) in the order they are tried."""
    order = []
    for provider in providers():
        if provider in PAID:  # only the model the user pays for, never another one
            default = DEFAULT_ANTHROPIC_MODEL if provider == "anthropic" else DEFAULT_OPENAI_MODEL
            order.append((provider, _paid_setting(f"{provider.upper()}_MODEL") or default))
            continue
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
        raise AIError(kind, "groq", str(exc), exc.status_code, _retry_after(exc.response.headers)) from exc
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


def _call_id(call_id: str) -> str:
    """Claude and OpenAI are strict about ids that another provider made up."""
    return re.sub(r"[^a-zA-Z0-9_-]", "_", call_id)[:64]


def _answer(text: str, calls: List[Tuple[str, str, str]]) -> Any:
    """An answer in the shape Groq uses. calls: (id, name, arguments as JSON)."""
    return SimpleNamespace(content=text or None, tool_calls=[
        SimpleNamespace(id=i, function=SimpleNamespace(name=n, arguments=a)) for i, n, a in calls] or None)


def _for_claude(messages: list) -> List[Dict[str, Any]]:
    turns: List[Dict[str, Any]] = []
    for m in messages:
        if m["role"] == "system":
            continue
        role, blocks = "assistant" if m["role"] == "assistant" else "user", []
        if m["role"] == "tool":
            blocks.append({"type": "tool_result", "tool_use_id": _call_id(m["tool_call_id"]), "content": m["content"]})
        elif (m.get("content") or "").strip():
            blocks.append({"type": "text", "text": m["content"]})
        for c in m.get("tool_calls") or []:
            try:
                args = json.loads(c["function"]["arguments"])
            except ValueError:
                args = None
            blocks.append({"type": "tool_use", "id": _call_id(c["id"]), "name": c["function"]["name"],
                           "input": args if isinstance(args, dict) else {}})
        if turns and turns[-1]["role"] == role:  # all results of one turn belong in one message
            turns[-1]["content"] += blocks
        elif blocks:
            turns.append({"role": role, "content": blocks})
    return turns


def _claude_client() -> Any:
    import anthropic  # here, because it takes a moment to load

    return anthropic.Anthropic(api_key=_paid_setting("ANTHROPIC_API_KEY"), base_url=ANTHROPIC_URL,
                               max_retries=0, timeout=300.0)


def _ask_anthropic(model: str, messages: list, options: Dict[str, Any]) -> Any:
    import anthropic

    extra: Dict[str, Any] = {}
    if options.get("tools"):
        extra["tools"] = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
                           "input_schema": t["function"]["parameters"]} for t in options["tools"]]
    if model.startswith(CLAUDE_WITH_FALLBACK):
        extra.update(betas=["server-side-fallback-2026-07-01"], fallbacks="default")
    try:
        # cache_control: the repeated part of a conversation costs a fraction. These models take no temperature.
        reply = _claude_client().beta.messages.create(
            model=model, max_tokens=max(options["max_tokens"], PAID_MAX_TOKENS), messages=_for_claude(messages),
            system="\n\n".join(m["content"] for m in messages if m["role"] == "system"),
            cache_control={"type": "ephemeral"}, **extra)
    except anthropic.APIStatusError as exc:
        status = exc.status_code
        if isinstance(exc, (anthropic.PaymentRequiredError, anthropic.EnforcedSpendLimitReachedError)) \
                or "credit balance" in str(exc).lower():
            kind = "credit"
        else:
            kind = {401: "key", 429: "limit"}.get(status, "server" if status >= 500 else "other")
        raise AIError(kind, "anthropic", str(exc), status, _retry_after(exc.response.headers)) from exc
    except anthropic.APIConnectionError as exc:
        raise AIError("network", "anthropic", str(exc)) from exc
    text = "".join(b.text for b in reply.content if b.type == "text")
    # Calls of an answer that was cut off or stopped may be incomplete and must not run
    calls = [(b.id, b.name, json.dumps(b.input)) for b in reply.content
             if b.type == "tool_use"] if reply.stop_reason == "tool_use" else []
    if reply.stop_reason == "refusal" or not (text or calls):
        raise AIError("other", "anthropic", f"Claude gave no answer (stop reason: {reply.stop_reason})")
    return _answer(text, calls)


def _retry_after(headers: Any) -> float:
    try:
        return float(headers.get("retry-after", ""))
    except ValueError:
        return 60.0


def _for_openai(messages: list) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for m in messages:
        if m["role"] == "tool":
            items.append({"type": "function_call_output", "call_id": _call_id(m["tool_call_id"]),
                          "output": m["content"]})
        elif m["role"] != "system" and m.get("content"):
            items.append({"role": m["role"], "content": m["content"]})
        items += [{"type": "function_call", "call_id": _call_id(c["id"]), "name": c["function"]["name"],
                   "arguments": c["function"]["arguments"]} for c in m.get("tool_calls") or []]
    return items


def _ask_openai(model: str, messages: list, options: Dict[str, Any]) -> Any:
    """The Responses API: OpenAI's newer models cannot call tools through Chat Completions."""
    body: Dict[str, Any] = {
        "model": model, "input": _for_openai(messages), "store": False,
        "instructions": "\n\n".join(m["content"] for m in messages if m["role"] == "system"),
        "max_output_tokens": max(options["max_tokens"], PAID_MAX_TOKENS)}
    if options.get("tools"):
        body["tools"] = [{"type": "function", "strict": False, **t["function"]} for t in options["tools"]]
    try:
        response = httpx.post(OPENAI_URL, json=body, timeout=300.0,
                              headers={"Authorization": f"Bearer {_paid_setting('OPENAI_API_KEY')}"})
    except httpx.HTTPError as exc:
        raise AIError("network", "openai", str(exc) or type(exc).__name__) from exc
    status = response.status_code
    if status != 200:
        if re.search(r"insufficient_quota|credit_balance_exhausted|spend_limit_exceeded", response.text):
            kind = "credit"
        else:
            kind = {401: "key", 429: "limit"}.get(status, "server" if status >= 500 else "other")
        raise AIError(kind, "openai", f"Error code: {status} - {response.text[:1500]}", status,
                      _retry_after(response.headers))
    try:
        reply = response.json()
        text = "".join(part.get("text") or part.get("refusal") or "" for item in reply["output"]
                       if item["type"] == "message" for part in item["content"])
        calls = [(i["call_id"], i["name"], i["arguments"]) for i in reply["output"]
                 if i["type"] == "function_call"] if reply["status"] == "completed" else []
    except (ValueError, LookupError, TypeError) as exc:
        raise AIError("server", "openai", "OpenAI sent an answer that could not be read") from exc
    if not (text or calls):
        raise AIError("other", "openai", f"OpenAI gave no answer (status: {reply['status']})")
    return _answer(text, calls)


ASK = {"anthropic": _ask_anthropic, "openai": _ask_openai, "groq": _ask_groq, "gemini": _ask_gemini}


# ---------------------------------------------------------------------------
# Asking, with the next model as a stand-in
# ---------------------------------------------------------------------------
def _ask(messages: list, **options: Any) -> Tuple[Any, str]:
    """The answer and the model that gave it."""
    chain = models()
    if not chain:
        raise RuntimeError("No AI key set. Add one to the .env file: GROQ_API_KEY or GEMINI_API_KEY (free), "
                           "ANTHROPIC_API_KEY or OPENAI_API_KEY (paid).")
    for last_round in (False, True):
        errors: List[AIError] = []
        for provider, model in chain:
            if any(e.kind in ("key", "network") and e.provider == provider for e in errors):
                continue  # its other models would fail the same way
            for attempt in range(TRIES):
                try:
                    return ASK[provider](model, messages, options), model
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
