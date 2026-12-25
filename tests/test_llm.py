"""All AI services behind one interface; the services are replaced at the HTTP level."""
import json

import anthropic
import httpx
import httpx2
import pytest
from groq import Groq

from src import chat, llm
from src.github_auth import set_env_value

GROQ_LIMIT = "Rate limit reached on requests per day (RPD): Limit 100"
GEMINI_DAY = '[{"error": {"code": 429, "details": [{"quotaId": "GenerateRequestsPerDayPerProject"}, {"retryDelay": "7s"}]}}]'


def answer(content="ok", **message):
    return httpx.Response(200, json={"id": "1", "object": "chat.completion", "created": 1, "model": "m", "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content, **message}}]})


@pytest.fixture
def services(monkeypatch):
    """services(groq=..., gemini=...) sets the keys; each handler gets the request body and returns a response."""
    log, slept = [], []

    def setup(groq=None, gemini=None):
        def handle(name, handler):
            def inner(request):
                body = json.loads(request.content)
                log.append((name, body["model"], body, request.headers["authorization"]))
                return handler(body)
            return httpx.MockTransport(inner)

        if groq:
            monkeypatch.setenv("GROQ_API_KEY", "gsk_mine")
            http = httpx.Client(transport=handle("groq", groq))
            monkeypatch.setattr(llm, "get_client", lambda: Groq(api_key="gsk_mine", http_client=http))
        if gemini:
            monkeypatch.setenv("GEMINI_API_KEY", "AIzaMine")
            client = httpx.Client(transport=handle("gemini", gemini))
            monkeypatch.setattr(llm.httpx, "post", client.post)
        monkeypatch.setattr(llm.time, "sleep", slept.append)
        return log, slept

    return setup


def test_gemini_alone(services):
    log, _ = services(gemini=lambda body: answer("```\nsalam\n```"))
    assert llm.chat("s", "u") == "salam"
    assert log[0][:2] == ("gemini", "gemini-3.8-flash") and log[0][3] == "Bearer AIzaMine"


def test_order_of_providers_and_models(services, monkeypatch):
    assert llm.models() == [] and llm.active_model() == ""
    services(groq=lambda b: answer(), gemini=lambda b: answer())
    assert llm.active_model() == "openai/gpt-oss-120b"
    monkeypatch.setenv("AI_PROVIDER", "Gemini")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-x")
    assert llm.models()[0] == ("gemini", "gemini-x") and llm.models()[-1][0] == "groq"


def test_gemini_takes_over_when_every_groq_model_is_used_up(services):
    limit = httpx.Response(429, headers={"retry-after": "864"}, json={"error": {"message": GROQ_LIMIT}})
    log, slept = services(groq=lambda b: limit, gemini=lambda b: answer("hi"))
    message, model = llm.chat_with_tools([{"role": "user", "content": "x"}], chat.TOOLS)
    assert message.content == "hi" and model == "gemini-3.8-flash" and not slept
    assert [entry[1] for entry in log] == [*llm.GROQ_MODELS, "gemini-3.8-flash"]


def test_everything_used_up_is_explained(services):
    limit = httpx.Response(429, headers={"retry-after": "864"}, json={"error": {"message": GROQ_LIMIT}})
    services(groq=lambda b: limit)
    with pytest.raises(llm.AIError) as error:
        llm.chat("s", "u")
    text = chat.explain_llm_error(error.value)
    assert "today's free Groq limit" in text and "14 minutes" in text and "Gemini key" in text


def test_gemini_day_limit_is_not_waited_for(services):
    log, slept = services(gemini=lambda b: httpx.Response(429, text=GEMINI_DAY))
    with pytest.raises(llm.AIError) as error:
        llm.chat("s", "u")
    assert error.value.daily and not slept and len(log) == 2
    assert "tomorrow" in chat.explain_llm_error(error.value)


def test_a_minute_limit_is_waited_for(services):
    replies = [httpx.Response(429, headers={"retry-after": "5"}, json={"error": {"message": "per minute"}})] * 3
    _, slept = services(groq=lambda b: replies.pop() if replies else answer("ok"))
    assert llm.chat("s", "u") == "ok" and slept == [5.5]


def test_bad_key_of_one_provider_uses_the_other(services):
    log, _ = services(groq=lambda b: httpx.Response(401, json={"error": {"message": "Invalid API Key"}}),
                      gemini=lambda b: answer("hi"))
    assert llm.chat("s", "u") == "hi" and len(log) == 2


def test_bad_gemini_key(services):
    services(gemini=lambda b: httpx.Response(400, text='[{"error": {"message": "Please pass a valid API key"}}]'))
    with pytest.raises(llm.AIError) as error:
        llm.chat("s", "u")
    assert "Gemini did not accept" in chat.explain_llm_error(error.value)


def test_no_key():
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        llm.chat("s", "u")


async def test_tool_call_signatures_travel_between_the_providers(services, tmp_path, monkeypatch):
    """Gemini gets its signature back; Groq never sees it; calls made by Groq get Google's placeholder."""
    monkeypatch.chdir(tmp_path)
    call = {"id": "a", "type": "function", "function": {"name": "command_help", "arguments": '{"command": "create_pr"}'}}
    signed = {**call, "extra_content": {"google": {"thought_signature": "SIG"}}}
    turns = [answer(None, tool_calls=[signed]), answer("done")]
    log, _ = services(groq=lambda b: answer(None, tool_calls=[call]) if len(b["messages"]) == 2 else answer("done"),
                      gemini=lambda b: turns.pop(0))
    monkeypatch.setenv("AI_PROVIDER", "gemini")
    session = chat.Chat()
    assert await session.handle("help")
    assert log[1][2]["messages"][2]["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "SIG"
    monkeypatch.setenv("AI_PROVIDER", "groq")
    llm.chat_with_tools(session._messages(), chat.TOOLS)
    assert "SIG" not in json.dumps(log[-1][2])

    turns.append(answer("hi"))
    monkeypatch.setenv("AI_PROVIDER", "gemini")
    session = chat.Chat()
    session.history = [{"role": "user", "content": "x"}, {"role": "assistant", "content": "", "tool_calls": [call]},
                       {"role": "tool", "tool_call_id": "a", "content": "r"}]
    llm.chat_with_tools(session._messages(), chat.TOOLS)
    assert "skip_thought_signature_validator" in json.dumps(log[-1][2])


@pytest.mark.parametrize("key, name", [("gsk_abc", "GROQ_API_KEY"), ("AIzaabc", "GEMINI_API_KEY"),
                                       ("AQ.abc", "GEMINI_API_KEY"), ("sk-ant-abc", "ANTHROPIC_API_KEY"),
                                       ("sk-proj-abc", "OPENAI_API_KEY"), ("sk-or-abc", None), ("hello", None)])
def test_key_goes_to_the_right_setting(monkeypatch, key, name):
    monkeypatch.setattr("getpass.getpass", lambda _: key)
    assert chat.ask_key() is bool(name)
    assert [n for n in ("GROQ_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY") if llm._setting(n)] == ([name] if name else [])


# ---------------------------------------------------------------------------
# Paid keys
# ---------------------------------------------------------------------------
# A conversation in which another provider made two calls
HISTORY = [{"role": "system", "content": "be nice"}, {"role": "user", "content": "x"},
           {"role": "assistant", "content": "", "tool_calls": [
               {"id": "a.1", "type": "function", "function": {"name": "status", "arguments": "{}"}},
               {"id": "b", "type": "function", "function": {"name": "diff", "arguments": "oops"}}]},
           {"role": "tool", "tool_call_id": "a.1", "content": "r1"},
           {"role": "tool", "tool_call_id": "b", "content": "r2"}, {"role": "user", "content": "next"}]


@pytest.fixture
def claude(monkeypatch):
    """claude(status, body) sets the key and answers every request with that; returns the requests."""
    log = []

    def setup(status, body):
        def handle(request):
            log.append(json.loads(request.content))
            return httpx2.Response(status, json=body)

        set_env_value("ANTHROPIC_API_KEY", "sk-ant-mine")
        client = anthropic.Anthropic(api_key="sk-ant-mine", max_retries=0,
                                     http_client=httpx2.Client(transport=httpx2.MockTransport(handle)))
        monkeypatch.setattr(llm, "_claude_client", lambda: client)
        monkeypatch.setattr(llm.time, "sleep", lambda _: None)
        return log
    return setup


def claude_reply(stop_reason, *content):
    return {"id": "m", "type": "message", "role": "assistant", "model": "claude-opus-5-6", "stop_reason": stop_reason,
            "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}, "content": list(content)}


@pytest.fixture
def openai(monkeypatch):
    log = []

    def setup(status, body):
        def handle(request):
            log.append((json.loads(request.content), request.headers["authorization"]))
            return httpx.Response(status, json=body)

        set_env_value("OPENAI_API_KEY", "sk-mine")
        monkeypatch.setattr(llm.httpx, "post", httpx.Client(transport=httpx.MockTransport(handle)).post)
        monkeypatch.setattr(llm.time, "sleep", lambda _: None)
        return log
    return setup


def test_claude_calls_tools(claude):
    log = claude(200, claude_reply("tool_use", {"type": "thinking", "thinking": "", "signature": "s"},
                                   {"type": "text", "text": "let me look"},
                                   {"type": "tool_use", "id": "t1", "name": "status", "input": {"a": 1}}))
    message, model = llm.chat_with_tools(HISTORY, chat.TOOLS)
    assert model == "claude-opus-5-6" and message.content == "let me look"
    call = message.tool_calls[0]
    assert (call.id, call.function.name, json.loads(call.function.arguments)) == ("t1", "status", {"a": 1})
    body = log[0]
    assert body["system"] == "be nice" and body["fallbacks"] == "default" and "temperature" not in body
    assert len(body["tools"]) == len(chat.TOOLS) and body["tools"][0]["input_schema"]["type"] == "object"
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "user"]
    assert [(b["id"], b["input"]) for b in body["messages"][1]["content"]] == [("a_1", {}), ("b", {})]
    assert [b.get("tool_use_id") for b in body["messages"][2]["content"]] == ["a_1", "b", None]


def test_calls_of_a_cut_off_claude_answer_do_not_run(claude):
    claude(200, claude_reply("max_tokens", {"type": "text", "text": "hm"},
                             {"type": "tool_use", "id": "t1", "name": "push", "input": {}}))
    assert llm.chat_with_tools(HISTORY, chat.TOOLS)[0].tool_calls is None


def test_claude_refusal_is_an_error(claude):
    claude(200, claude_reply("refusal"))
    with pytest.raises(llm.AIError, match="refusal"):
        llm.chat("s", "u")


@pytest.mark.parametrize("status, error, kind", [
    (401, {"type": "authentication_error", "message": "invalid key"}, "key"),
    (400, {"type": "invalid_request_error", "message": "Your credit balance is too low"}, "credit"),
    (402, {"type": "billing_error", "message": "x"}, "credit"),
    (429, {"type": "rate_limit_error", "message": "x", "details": {"error_code": "enforced_spend_limit_reached"}}, "credit"),
    (529, {"type": "overloaded_error", "message": "x"}, "server")])
def test_claude_errors(claude, status, error, kind):
    claude(status, {"type": "error", "error": error})
    with pytest.raises(llm.AIError) as caught:
        llm.chat("s", "u")
    assert caught.value.kind == kind and "Claude" in chat.explain_llm_error(caught.value)


def test_openai_calls_tools(openai):
    log = openai(200, {"status": "completed", "output": [
        {"type": "reasoning", "summary": []},
        {"type": "message", "content": [{"type": "output_text", "text": "ok"}]},
        {"type": "function_call", "id": "fc", "call_id": "c1", "name": "status", "arguments": "{}"}]})
    message, model = llm.chat_with_tools(HISTORY, chat.TOOLS)
    assert model == "gpt-6.2-sol" and message.content == "ok" and message.tool_calls[0].id == "c1"
    body, login = log[0]
    assert login == "Bearer sk-mine" and body["instructions"] == "be nice" and body["store"] is False
    assert body["tools"][0]["type"] == "function" and body["tools"][0]["name"]
    assert [i.get("type", i.get("role")) for i in body["input"]] == [
        "user", "function_call", "function_call", "function_call_output", "function_call_output", "user"]
    assert body["input"][1]["call_id"] == body["input"][3]["call_id"] == "a_1"


def test_calls_of_a_cut_off_openai_answer_do_not_run(openai):
    openai(200, {"status": "incomplete", "output": [
        {"type": "function_call", "call_id": "c1", "name": "push", "arguments": "{"}]})
    with pytest.raises(llm.AIError, match="incomplete"):
        llm.chat_with_tools(HISTORY, chat.TOOLS)


@pytest.mark.parametrize("status, code, kind", [(401, "invalid_api_key", "key"), (429, "insufficient_quota", "credit"),
                                                (429, "credit_balance_exhausted", "credit"),
                                                (429, "rate_limit_exceeded", "limit")])
def test_openai_errors(openai, status, code, kind):
    openai(status, {"error": {"code": code, "message": "x"}})
    with pytest.raises(llm.AIError) as caught:
        llm.chat("s", "u")
    assert caught.value.kind == kind and "OpenAI" in chat.explain_llm_error(caught.value)


def test_paid_goes_first_and_free_takes_over(services, claude, monkeypatch):
    services(groq=lambda b: answer("from groq"))
    claude(402, {"type": "error", "error": {"type": "billing_error", "message": "x"}})
    assert llm.providers() == ["anthropic", "groq"]
    assert llm.chat("s", "u") == "from groq"
    monkeypatch.setenv("AI_PROVIDER", "groq")
    assert llm.providers() == ["groq", "anthropic"]
    monkeypatch.setenv("AI_PROVIDER", "Claude")
    set_env_value("ANTHROPIC_MODEL", "claude-haiku-5-5")
    assert llm.active_model() == "claude-haiku-5-5"


def test_paid_keys_of_other_programs_are_not_used(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-other")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-other")
    assert llm.providers() == []
