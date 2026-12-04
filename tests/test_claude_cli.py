"""Tests for the Claude Code CLI runner: quota detection and telemetry.

The subprocess is faked, so no CLI or subscription is needed.
"""

import asyncio
import json

import pytest

import crawler.ai.claude_cli as cli
from crawler.ai.claude_cli import ClaudeCLIError, ClaudeQuotaExhausted

SCHEMA = {"type": "object"}


class _FakeProc:
    def __init__(self, returncode, stdout, stderr=""):
        self.returncode = returncode
        self._stdout = stdout.encode("utf-8")
        self._stderr = stderr.encode("utf-8")

    async def communicate(self, input=None):
        return self._stdout, self._stderr

    def kill(self):
        pass

    async def wait(self):
        return self.returncode


@pytest.fixture
def fake_cli(monkeypatch):
    """Queue (returncode, stdout, stderr) responses for successive CLI runs."""
    responses = []
    calls = {"n": 0}

    async def fake_exec(*args, **kwargs):
        calls["n"] += 1
        return _FakeProc(*responses.pop(0))

    monkeypatch.setattr(cli.asyncio, "create_subprocess_exec", fake_exec)
    cli.telemetry.reset()
    yield responses, calls
    cli.telemetry.reset()


def _success(structured, **extra):
    envelope = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 2,
        "duration_ms": 1200,
        "total_cost_usd": 0.05,
        "usage": {
            "input_tokens": 100,
            "output_tokens": 50,
            "cache_creation_input_tokens": 1000,
            "cache_read_input_tokens": 2000,
        },
        "modelUsage": {"claude-sonnet-5-5": {"inputTokens": 100}},
        "result": "",
        "structured_output": structured,
    }
    envelope.update(extra)
    return json.dumps(envelope)


def _run(**kwargs):
    return asyncio.run(cli.run_structured_prompt("prompt", SCHEMA, model="sonnet", timeout=5, **kwargs))


def test_success_with_quota_phrase_in_model_output_does_not_raise(fake_cli):
    responses, calls = fake_cli
    structured = {"results": [{"article_id": 1, "summary": "The new policy says usage limit reached for GPUs; debt limit reached."}]}
    responses.append((0, _success(structured, result="You've hit your usage limit on nothing: limit reached"), ""))

    out = _run()
    assert out == structured
    assert calls["n"] == 1
    assert cli.telemetry.quota_hit is False


def test_error_envelope_with_quota_message_raises_without_retry(fake_cli):
    responses, calls = fake_cli
    envelope = {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "result": "Claude AI usage limit reached|1767225600",
        "num_turns": 1,
    }
    responses.append((1, json.dumps(envelope), ""))

    with pytest.raises(ClaudeQuotaExhausted):
        _run()
    assert calls["n"] == 1
    assert cli.telemetry.quota_hit is True
    assert cli.telemetry.by_type["analysis"]["attempts"] == 1


def test_is_error_envelope_quota_with_zero_exit_raises(fake_cli):
    responses, _ = fake_cli
    envelope = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                "result": "You've hit your session limit · resets 3pm"}
    responses.append((0, json.dumps(envelope), ""))
    with pytest.raises(ClaudeQuotaExhausted):
        _run()


def test_nonzero_exit_with_quota_in_stderr_raises(fake_cli):
    responses, _ = fake_cli
    responses.append((1, "", "Error: You've hit your weekly limit"))
    with pytest.raises(ClaudeQuotaExhausted):
        _run()


def test_nonzero_exit_with_quota_in_plain_stdout_raises(fake_cli):
    responses, _ = fake_cli
    responses.append((1, "Claude AI usage limit reached", ""))
    with pytest.raises(ClaudeQuotaExhausted):
        _run()


def test_error_max_turns_is_not_quota_and_is_retried(fake_cli):
    responses, calls = fake_cli
    max_turns = {
        "type": "result", "subtype": "error_max_turns", "is_error": True, "num_turns": 3,
        "result": "summary text mentioning a limit reached in enrollment",
        "usage": {"input_tokens": 10, "output_tokens": 7000},
        "total_cost_usd": 0.39,
        "modelUsage": {"claude-sonnet-4-5": {}},
    }
    responses.append((1, json.dumps(max_turns), ""))
    responses.append((0, _success({"results": []}), ""))

    attempts = []
    out = _run(on_attempt=lambda: attempts.append(1))
    assert out == {"results": []}
    assert calls["n"] == 2
    assert len(attempts) == 2
    assert cli.telemetry.quota_hit is False


def test_non_quota_failure_raises_cli_error_after_two_attempts(fake_cli):
    responses, calls = fake_cli
    responses.append((1, "", "network down"))
    responses.append((1, "", "network down"))
    with pytest.raises(ClaudeCLIError):
        _run()
    assert calls["n"] == 2
    assert cli.telemetry.by_type["analysis"]["errors"] == 2


def test_telemetry_aggregates_every_attempt_by_call_type(fake_cli):
    responses, _ = fake_cli
    # Attempt 1 fails (no structured_output) but still carries usage
    responses.append((0, _success(None, subtype="error_max_turns", is_error=True,
                                  modelUsage={"claude-sonnet-4-5": {}}), ""))
    responses.append((0, _success({"picks": []}), ""))

    _run(call_type="editorial")

    data = cli.telemetry.as_dict()
    ed = data["by_call_type"]["editorial"]
    assert ed["attempts"] == 2
    assert ed["errors"] == 1
    assert ed["subtypes"] == {"error_max_turns": 1, "success": 1}
    assert ed["input_tokens"] == 200
    assert ed["output_tokens"] == 100
    assert ed["cache_creation_input_tokens"] == 2000
    assert ed["cache_read_input_tokens"] == 4000
    assert ed["num_turns"] == 4
    assert ed["duration_ms"] == 2400
    assert ed["total_cost_usd"] == pytest.approx(0.10)
    assert ed["models"] == ["claude-sonnet-4-5", "claude-sonnet-5-5"]
    assert data["by_call_type"]["analysis"]["attempts"] == 0
    assert data["by_call_type"]["probe"]["attempts"] == 0
    assert data["totals"]["attempts"] == 2
    line = cli.telemetry.summary_line()
    assert "2 calls" in line and "claude-sonnet-5-5" in line


def test_long_stdout_is_parsed_untruncated(fake_cli):
    responses, _ = fake_cli
    structured = {"results": [{"article_id": i, "summary": "x" * 400} for i in range(20)]}
    stdout = _success(structured)
    assert len(stdout) > 5000
    responses.append((0, stdout, ""))
    assert _run() == structured


def test_timeout_is_recorded(monkeypatch):
    class _SlowProc(_FakeProc):
        async def communicate(self, input=None):
            await asyncio.sleep(10)

    async def fake_exec(*args, **kwargs):
        return _SlowProc(0, "")

    monkeypatch.setattr(cli.asyncio, "create_subprocess_exec", fake_exec)
    cli.telemetry.reset()
    with pytest.raises(ClaudeCLIError):
        asyncio.run(cli.run_structured_prompt("p", SCHEMA, model="sonnet", timeout=0.01))
    assert cli.telemetry.by_type["analysis"]["subtypes"] == {"timeout": 2}
    cli.telemetry.reset()


@pytest.mark.parametrize(
    "message",
    [
        "You've hit your Sonnet limit · resets 3pm",
        "You've hit your 5-hour limit · resets 2am (UTC)",
        "You’ve hit your Opus limit · resets Dec 5",
        "You've hit your weekly limit",
        "You've reached your Fable limit for this week.",
        "You're out of usage credits",
        "Usage limit reached · resets 4pm",
    ],
)
def test_current_cli_quota_wording_raises(fake_cli, message):
    responses, calls = fake_cli
    envelope = {"type": "result", "subtype": "success", "is_error": True, "result": message}
    responses.append((1, json.dumps(envelope), ""))
    with pytest.raises(ClaudeQuotaExhausted):
        _run()
    assert calls["n"] == 1
    assert cli.telemetry.quota_hit is True


@pytest.mark.parametrize(
    "message",
    ["Context limit reached · /compact or /clear to continue", "Subagent nesting limit reached (depth 3 of 3)"],
)
def test_non_quota_limit_errors_are_not_quota(fake_cli, message):
    responses, calls = fake_cli
    envelope = {"type": "result", "subtype": "success", "is_error": True, "result": message}
    responses.append((1, json.dumps(envelope), ""))
    responses.append((1, json.dumps(envelope), ""))
    with pytest.raises(ClaudeCLIError):
        _run()
    assert calls["n"] == 2
    assert cli.telemetry.quota_hit is False


def test_missing_structured_output_counts_as_error(fake_cli):
    responses, _ = fake_cli
    responses.append((0, _success(None), ""))
    responses.append((0, _success({"results": []}), ""))
    assert _run() == {"results": []}
    bucket = cli.telemetry.by_type["analysis"]
    assert bucket["attempts"] == 2
    assert bucket["errors"] == 1
    assert bucket["subtypes"] == {"missing_structured_output": 1, "success": 1}


def test_cancelled_call_kills_cli_process(monkeypatch):
    procs = []

    class _HangingProc(_FakeProc):
        killed = False

        async def communicate(self, input=None):
            await asyncio.sleep(10)

        def kill(self):
            self.killed = True

    async def fake_exec(*args, **kwargs):
        proc = _HangingProc(None, "")
        procs.append(proc)
        return proc

    monkeypatch.setattr(cli.asyncio, "create_subprocess_exec", fake_exec)
    cli.telemetry.reset()

    async def scenario():
        task = asyncio.create_task(
            cli.run_structured_prompt("p", SCHEMA, model="sonnet", timeout=30)
        )
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert len(procs) == 1 and procs[0].killed
    assert cli.telemetry.by_type["analysis"]["subtypes"] == {"cancelled": 1}
    cli.telemetry.reset()
