"""LLM judge for generated text: accuracy against the repository (1-5) and "acceptable without edits"."""
from collections.abc import Callable
from typing import Any

from src import llm

JUDGE_MODEL = "openai/gpt-oss-20b"
JUDGE_MAX_TOKENS = 1500
MAX_TEXT = 4000

JUDGE_SYSTEM = (
    "You are a strict reviewer of text written for a GitHub repository (a README, an issue, a pull request "
    "description, a code review or release notes). Judge it against the request and the repository contents shown. "
    "Score accuracy and usefulness from 1 to 5: 5 = accurate, specific and complete; 3 = mostly right but generic "
    "or missing something important; 1 = wrong, invented or useless. Claims about features, files or behaviour that "
    "the contents do not support count as errors. acceptable = it could be published as it is, without edits.\n"
    'Return only JSON: {"score": <1-5>, "acceptable": <true|false>, "reason": "<one sentence>"}'
)


def judge_prompt(request: str, kind: str, snapshot: str, text: str) -> str:
    return (f"Request: {request}\nKind of text: {kind}\n\nRepository contents:\n{snapshot or '(empty repository)'}"
            f"\n\nText to judge:\n{text[:MAX_TEXT]}")


def parse_verdict(raw: str) -> dict[str, Any]:
    """Validate the judge's JSON; raises ValueError if it is unusable."""
    data = llm.parse_json(raw)
    score = data.get("score")
    if isinstance(score, str) and score.strip().isdigit():
        score = int(score.strip())
    if not isinstance(score, int) or isinstance(score, bool) or not 1 <= score <= 5:
        raise ValueError(f"judge score is not 1-5: {score!r}")
    acceptable = data.get("acceptable")
    if isinstance(acceptable, str):
        acceptable = acceptable.strip().lower() in ("true", "yes")
    if not isinstance(acceptable, bool):
        raise ValueError(f"judge 'acceptable' is not true/false: {acceptable!r}")
    return {"score": score, "acceptable": acceptable, "reason": str(data.get("reason") or "")[:300]}


def groq_judge_call(system: str, user: str) -> str:
    response = llm.get_client().chat.completions.create(
        model=JUDGE_MODEL, temperature=0, max_tokens=JUDGE_MAX_TOKENS,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
    )
    return response.choices[0].message.content or ""


def judge(request: str, kind: str, snapshot: str, text: str,
          call: Callable[[str, str], str] | None = None) -> dict[str, Any]:
    raw = (call or groq_judge_call)(JUDGE_SYSTEM, judge_prompt(request, kind, snapshot, text))
    return parse_verdict(raw)
