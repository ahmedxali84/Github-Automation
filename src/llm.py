import json
import re
from typing import Any

from groq import BadRequestError, Groq

from src.github_auth import _setting

# Groq retired mixtral-8x7b-32768; override with GROQ_MODEL in .env if needed.
DEFAULT_MODEL = "openai/gpt-oss-120b"


def get_client() -> Groq:
    api_key = _setting("GROQ_API_KEY")
    if not api_key:
        raise RuntimeError(
            "GROQ_API_KEY not set. Get a free key at https://console.groq.com/keys "
            "and add a line GROQ_API_KEY=... to the .env file."
        )
    # Retries cover Groq's free-tier rate limits (HTTP 429).
    return Groq(api_key=api_key, max_retries=5)


def get_model() -> str:
    return _setting("GROQ_MODEL") or DEFAULT_MODEL


def strip_code_fence(text: str) -> str:
    """Remove a ```markdown ... ``` wrapper the model sometimes adds."""
    text = text.strip()
    match = re.fullmatch(r"```[a-zA-Z]*\n(.*)\n```", text, flags=re.DOTALL)
    return match.group(1).strip() if match else text


def chat(system: str, user: str, max_tokens: int = 2048, temperature: float = 0.3) -> str:
    response = get_client().chat.completions.create(
        model=get_model(),
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        temperature=temperature,
        max_tokens=max_tokens,
    )
    return strip_code_fence(response.choices[0].message.content or "")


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


def chat_with_tools(messages: list, tools: list, max_tokens: int = 2000) -> Any:
    """One turn of a tool-calling conversation; returns the assistant message (content and/or tool_calls)."""
    client = get_client()
    for attempt in range(3):
        try:
            response = client.chat.completions.create(
                model=get_model(), messages=messages, tools=tools, tool_choice="auto",
                temperature=0.2, max_tokens=max_tokens,
            )
            return response.choices[0].message
        except BadRequestError as exc:
            # The model sometimes writes a malformed tool call; Groq rejects it and a new try usually works
            if attempt == 2 or "tool" not in str(exc).lower():
                raise
    raise AssertionError("unreachable")
